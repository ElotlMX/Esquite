import copy
import csv
import datetime
import hashlib
import json
import logging
import os
import tempfile
import uuid
from pathlib import Path

import yaml
from django.conf import settings
from django.contrib import messages
from django.core.files.uploadedfile import UploadedFile
from elasticsearch import Elasticsearch
from elasticsearch import exceptions as es_exceptions
from elasticsearch.helpers import bulk

LOGGER = logging.getLogger(__name__)

# Cliente de `elasticsearch`
es = Elasticsearch([settings.ELASTIC_URL])

# Versiones del formato de respaldo. La versión 1 es el ``csv`` plano que
# exportaba Esquite hasta ahora: cabecera con los campos del índice y un
# renglón por documento, sin el ``_id`` de Elasticsearch. La versión 2 agrega
# una línea de metadatos, la columna ``_id`` y una línea final autoritativa.
BACKUP_VERSION = 2
BACKUP_PREFIX = "#esquite-backup:"
BACKUP_END_PREFIX = "#esquite-end:"
# Columna con el ``_id`` de Elasticsearch. Sin ella un restore solo puede
# appendear renglones (ver docs/design/restore-backup-plan.md, sección 3)
BACKUP_ID_FIELD = "_id"
# Campos mínimos sin los cuales un respaldo no se puede restaurar
BACKUP_REQUIRED_FIELDS = ("document_id", "document_name", "l1", "l2")
# Renglones por lote al expulsar datos con scroll
EXPORT_SCROLL_SIZE = 1000
# Renglones por petición al restaurar: los campos de texto miden kilómetros,
# lotes chicos mantienen cada petición de bulk pequeña
RESTORE_BULK_CHUNK_SIZE = 500


class _CsvLineBuffer:
    """**Adaptador que permite usar ``csv.writer`` con un generador**

    ``csv.writer`` escribe en un objeto con método ``write``. Este acumulador
    expone el último renglón generado para que el llamador lo transmita y lo
    incluya en la suma de verificación.
    """

    def __init__(self):
        self.line = ""

    def write(self, value):
        self.line += value
        return len(value)

    def pop(self):
        """Devuelve el renglón acumulado y limpia el buffer"""
        line, self.line = self.line, ""
        return line


def get_corpus_info(request):
    """**Función que obtiene la información general del corpus**

    Está función utiliza el framework de ``Elasticsearch`` llamado
    *aggregations* para obtener los ids del corpus. Con cada uno se
    obtienen los nombres de documentos, nombres de archivos y total:>>.

    :return: El total de documentos y una lista con información de los
    documentos
    :rtype: int, list
    """
    ids_filters = {
        "size": 0,  # No interesan resultados del corpus. Solo los documentos
        "aggs": {
            "ids": {
                "terms": {
                    "field": "document_id",
                    "size": 1000,  # TODO: Modificar la cantidad dinamicamente
                }
            }
        },
    }
    docs = []
    total = 0
    LOGGER.info("Buscando documentos")
    try:
        r = es.search(index=settings.INDEX, body=ids_filters)
        buckets = r["aggregations"]["ids"]["buckets"]
        LOGGER.info("Documentos actuales::" + str(len(buckets)))
        for bucket in buckets:
            total += int(bucket["doc_count"])
            document = get_document_info(bucket["key"])
            document["count"] = bucket["doc_count"]
            docs.append(document)
    except es_exceptions.ConnectionError as e:
        LOGGER.error(f"No hay conexión a Elasticsearch:: {e}")
        LOGGER.error(f"No se pudo conectar al indice:: {settings.INDEX}")
        LOGGER.error(f"URL:: {settings.ELASTIC_URL}")
        total = 0
        docs = []
        msg = f"No se pudo conectar al índice: <i>{settings.INDEX}</i>"
        messages.error(request, msg)
        msg = "TIP: ¿Está corriendo la instancia de Elasticsearch? ¿Existe el \
        índice?"
        messages.info(request, msg)
    except es_exceptions.NotFoundError:
        LOGGER.error("No se encontró el indice::" + settings.INDEX)
        LOGGER.error("URL::" + settings.ELASTIC_URL)
        total = 0
        docs = []
        msg = f"Parece que no existe el índice <b>{settings.INDEX}</b>"
        messages.warning(request, msg)
    return total, docs


def pdf_uploader(file, name, overwrite=False):
    """**Función encargada de cargar y guardar el archivo pdf de un nuevo
    documento**

    :param file: ``pdf`` enviado por medio del objeto ``request``
    :type: ``FileField``
    :param name: Nombre del archivo PDF
    :type: str
    :param overwrite: ``True`` reemplaza un PDF existente con el mismo nombre.
        Por defecto ``False``: si el nombre ya existe se agrega un sufijo
        (``nombre_1.pdf``) para no sobrescribir el archivo de otro documento.
        La restauración pasa ``True`` porque el respaldo referencia los PDF por
        su nombre exacto y un sufijo dejaría el enlace huérfano
    :type: bool
    :return: Nombre real del archivo guardado, o ``False`` si el nombre es
        inválido
    :rtype: str
    """
    LOGGER.info(f"Subiendo archivo PDF::{name}")
    # El nombre llega del cliente: sin el basename, "../../x.pdf" escribiría
    # fuera de MEDIA_ROOT
    name = os.path.basename(name)
    if name in ("", ".", ".."):
        LOGGER.error(f"Nombre de PDF inválido::{name}")
        return False
    stem, ext = os.path.splitext(name)
    counter = 1
    path_to_save = settings.BASE_DIR + settings.MEDIA_ROOT + name
    if not overwrite:
        while os.path.exists(path_to_save):
            name = f"{stem}_{counter}{ext}"
            path_to_save = settings.BASE_DIR + settings.MEDIA_ROOT + name
            counter += 1
    # Un despliegue nuevo no trae media/ y el respaldo la necesita desde el
    # primer PDF
    os.makedirs(os.path.dirname(path_to_save), exist_ok=True)
    LOGGER.debug(f"Path de PDF::{path_to_save}")
    with open(path_to_save, "wb+") as destination:
        destination.writelines(file.chunks())
    return name


def save_csv_temporarily(csv_file: UploadedFile) -> Path | None:
    """**Escribe un archivo ``csv`` de forma temporal**

    Esta función escribe el ``csv`` en disco para posteriormente
    subirlo al indice de ``Elasticsearch``

    :param csv_file: ``csv`` enviado por medio del objeto ``request``
    :type: ``FileField``
    :param file_name: Nombre del archivo ``csv``
    :type: str
    :return: ``True`` si se guardo correctamente
    :rtype: bool
    """
    if not hasattr(csv_file, "chunks"):
        LOGGER.error(
            f"Objeto de archivo inválido: Se esperaba un UploadedFile con método .chunks(), se recibió {type(csv_file)}"
        )
        return None

    LOGGER.debug(f"Guardando CSV temporal::{csv_file.name}")

    try:
        # Creamos un archivo temporal
        # delete=False es necesario para que el archivo persista
        # después de cerrar el contexto y pueda ser leído por Elasticsearch.
        with tempfile.NamedTemporaryFile(delete=False, suffix=".csv") as tmp_file:
            for chunk in csv_file.chunks():
                tmp_file.write(chunk)

            return Path(tmp_file.name)
    except PermissionError:
        LOGGER.error(
            f"Permiso denegado al intentar escribir {csv_file.name}.csv en disco"
        )
    except OSError as e:
        LOGGER.error(f"Error I/O del OS al guardar el CSV temporal: {e}")
    except Exception as e:
        LOGGER.exception(f"Error inesperado al guardar CSV temporal: {e}")
    return None


def header_normalizer(header: str) -> list:
    """**Normaliza la cabecera del archivo ``csv``**

    Esta función normaliza la cabecera del archivo ``csv``. Convierte
    todos los caracteres a minúsculas y elimina espacios en blanco.
    Además rechaza nombres vacíos, columnas duplicadas y cabeceras sin
    las columnas obligatorias ``l1`` y ``l2``.

    :param header: Cabecera del archivo ``csv``
    :type: str
    :return: Cabecera normalizada como lista
    :rtype: list
    """
    if not isinstance(header, str):
        LOGGER.error(
            f"Se esperaba un string para la cabecera, se recibió {type(header)}"
        )
        raise ValueError("La cabecera debe ser un string")

    if not header:
        LOGGER.warning("Se recibió una cabecera vacía")
        raise ValueError("La cabecera no puede estar vacía")

    header_list = [h.strip().lower() for h in next(csv.reader([header]), [])]

    # Reject blank column names (e.g. trailing comma or ",," in the line)
    if any(not name for name in header_list):
        LOGGER.error(
            f"La cabecera del CSV contiene nombres de columna vacíos. Columnas encontradas: {header_list}"
        )
        raise ValueError("La cabecera del CSV contiene nombres de columna vacíos")

    # Check if the header is empty after normalization
    if not header_list:
        LOGGER.error("La cabecera del CSV está vacía después de la normalización")
        raise ValueError(
            "La cabecera del CSV no puede estar vacía después de la normalización"
        )

    # Check l1 and l2 columns
    if "l1" not in header_list or "l2" not in header_list:
        LOGGER.error(
            f"La cabecera del CSV debe contener las columnas 'l1' y 'l2'. Columnas encontradas: {format(header_list)}"
        )
        raise ValueError(
            f"La cabecera del CSV debe contener las columnas 'l1' y 'l2'. Columnas encontradas: {format(format(header_list))}"
        )

    # Reject duplicate columns in the header
    if len(header_list) != len(set(header_list)):
        LOGGER.error(
            f"La cabecera del CSV contiene columnas duplicadas. Columnas encontradas: {format(header_list)}"
        )
        raise ValueError("La cabecera del CSV contiene columnas duplicadas")

    return header_list


def csv_reader(csv_filename: Path) -> tuple[list, str]:
    """**Lee datos del corpus paralelo de un archivo ``csv``**

    Esta función lee datos del corpus paralelo desde un archivo ``csv``.
    Devuelve un par de objetos, el header como lista y el contenido
    como cadena de texto.

    :param csv_filename: Nombre del archivo ``csv``
    :type csv_filename: str
    :return: Header del archivo y el contenido como texto plano
    :rtype: list, str
    """
    try:
        with open(csv_filename, "r", encoding="utf-8") as f:
            header = header_normalizer(f.readline())
            csv_data = f.read().strip("\n")
    except FileNotFoundError:
        LOGGER.error(f"Archivo CSV no encontrado: {csv_filename}")
        raise
    except Exception as e:
        LOGGER.exception(f"Error al leer el archivo CSV {csv_filename}: {e}")
        raise
    return header, csv_data


def csv_uploader(csv_path, doc_name, pdf_file, doc_id="", extra_fields=False):
    """**Función encargada de cargar nuevas líneas al corpus**

    Manipula los archivos mandados desde formulario y los carga al
    corpus de Tsunkua por medio del API de elasticsearch. Se espera que
    la primera columna del archivo csv sea el texto en español, la
    segunda columna sea el texto en otomí y la tercera columna sea la
    variante(s)

    :param csv_name: Nombre del archivo csv con el texto alineado
    :type: str
    :param doc_name: Nombre del documento a cargar
    :type: str
    :param pdf_file: Nombre del archivo PDF del documento
    :type: str
    :return: Número de líneas cargadas al corpus
    :rtype: int
    """
    LOGGER.info(f"Subiendo nuevo CSV::{csv_path}")
    # Subiendo al indice de Elasticsearch
    LOGGER.info(f"Subiendo al indice de Elasticsearch::{settings.INDEX}")
    # Si no existe el documento se crea un nuevo id
    if not doc_id:
        doc_id = str(uuid.uuid4()).replace("-", "")[:24]
    # El archivo se recorre como objeto de texto y se descarta cada registro
    # vacío despues de analizarlo: dividir el contenido por "\n" destruiría los
    # campos entre comillas que contienen saltos de línea
    rows = []
    header = None
    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        for record in csv.reader(f):
            if not record:
                continue
            if header is None:
                header = [field.strip().lower() for field in record]
                continue
            rows.append(record)
    if extra_fields:
        # Toma en cuenta los campos del header del csv
        fields = header or []
    else:
        # Agrega solo los campos existentes en el indice
        fields = get_index_config()["mappings"]["properties"]
        fields = set(header or []).intersection(set(fields))
    res = bulk(es, data_generator(rows, fields, doc_name, pdf_file, doc_id, header))
    LOGGER.info(f"Lineas agreadas::{res[0]}")
    if res[1]:
        LOGGER.warning(f"Lineas erroneas::{res[1]}")
    LOGGER.debug(f"Eliminando csv temporal::{csv_path}")
    os.remove(csv_path)
    # Se cuentan registros, no fragmentos físicos: un campo multilínea sigue
    # siendo un renglón
    return len(rows)


def data_generator(
    data_rows: list,
    fields: list,
    doc_name: str,
    pdf_file: str,
    doc_id: str,
    header: list,
):
    """**Genera los datos a ser indexados**

    :param data_rows: Registros ya analizados del archivo csv
    :type data_rows: list
    :param fields: Columnas del csv
    :type fields: list
    :param doc_name: Nombre del documento
    :type doc_name: str
    :param pdf_file: Nombre del archivo PDF
    :type pdf_file: str
    :param doc_id: Identificador del documento
    :type doc_id: str
    :param header: Cabecera del archivo csv
    :type header: list
    :yield: Diccionario con los datos a indexar
    :rtype: dict
    """
    for text in data_rows:
        # If there are text in lang 1 and lang 2 then index data
        if text[header.index("l1")] and text[header.index("l2")]:
            document = {
                "_index": settings.INDEX,
                "pdf_file": pdf_file,
                "document_id": doc_id,
                "document_name": doc_name,
            }
            for field in fields:
                if field in ["document_name", "pdf_file", "document_id"]:
                    continue
                else:
                    document[field] = text[header.index(field)]
            yield document


def get_document_info(_id):
    """**Obtiene información de un documento de Elasticsearch**

    Función encargada de obtener el nombre de documento,
    nombre del archivo asociado al documento e identificador
    por medio del id

    :param _id: Identificador del documento
    :type: str
    :return: Diccionario con nombre, archivo e identificador
    :rtype: dict
    """
    query_base = {
        "version": True,
        "size": 1,
        "query": {
            "query_string": {"query": "document_id:" + _id, "analyze_wildcard": True}
        },
    }
    r = es.search(index=settings.INDEX, body=query_base)
    if r["hits"]["hits"]:
        data = r["hits"]["hits"][0]["_source"]
    else:
        LOGGER.error("Data not found ID::{}".format(_id))
        data = {
            "name": "Not Found",
            "pdf_file": "Not Found",
            "document_name": "Not_Found",
        }
    name = data["document_name"]
    file = data["pdf_file"]
    # TODO: Agregar mas información útil
    return {"name": name, "file": file, "id": _id}


def check_extra_fields(fields, full=False) -> set:
    """Revisa si existen campos adicionales a los default

    :param fields: Campos del usuario presentes en la cabecera del ``csv``
    :type: list
    :param full: Bandera opcional si se requieren los campos completos. Por
    ejemplo cuando se sube un respaldo de la base de datos
    :type: bool
    :return: Los campos adicionales encontrados si existen
    :rtype: set
    """
    # If user already create custom configurations
    if os.path.isfile("user-elastic-config.json"):
        with open("user-elastic-config.json") as json_file:
            configs = json.loads(json_file.read())
    # Using default configurations
    else:
        with open("elastic-config.json") as json_file:
            configs = json.loads(json_file.read())
    default_fields = configs["mappings"]["properties"].keys()
    if full:
        # Remove additional fields
        del default_fields["document_id"]
        del default_fields["document_name"]
        del default_fields["pdf_file"]

    # Aditional fields
    if set(fields) - set(default_fields) != set():
        aditional_fields = set(fields) - set(default_fields)
    else:
        aditional_fields = set()
    return aditional_fields


def update_config(config):
    """Actualiza las configuraciones locales de elasticsearch"""
    with open("user-elastic-config.json", "w") as json_file:
        json.dump(config, json_file, indent=2)
    return 0


def update_index_name(new_index_name):
    with open("env.yaml", "r") as f:
        env_configs = yaml.load(f, Loader=yaml.FullLoader)
        env_configs["INDEX"] = new_index_name
    with open("env.yaml", "w") as f:
        yaml.dump(env_configs, f)
    settings.INDEX = new_index_name
    return 0


def get_index_config():
    # If user already create custom configurations
    if os.path.isfile("user-elastic-config.json"):
        with open("user-elastic-config.json") as json_file:
            configs = json.loads(json_file.read())
    # Using default configurations
    else:
        with open("elastic-config.json") as json_file:
            configs = json.loads(json_file.read())
    return configs


# Ajustes del índice nuevo durante una restauración: sin refrescados ni réplicas
# mientras se carga el corpus completo; se revierten al terminar
RESTORE_INDEX_SETTINGS = {"refresh_interval": "-1", "number_of_replicas": 0}


def backup_metadata_line(index, rows, exported, sha256="", skipped=0):
    """**Construye la línea de metadatos de un respaldo**

    La línea inicia con ``#`` para que ningún analizador de ``csv`` la
    confunda con un renglón de datos.

    :param index: Nombre del índice de ``Elasticsearch`` respaldado
    :type: str
    :param rows: Renglones del respaldo, o ``None`` si aún no se conocen
    :type: int
    :param exported: Marca de tiempo de la exportación en formato ISO-8601
    :type: str
    :param sha256: Suma de verificación del payload, vacía si no se calcula
    :type: str
    :param skipped: Renglones omitidos por carecer de ``l1`` o ``l2``
    :type: int
    :return: La línea de metadatos terminada en salto de línea
    :rtype: str
    """
    fields = [f"version={BACKUP_VERSION}", f"index={index}"]
    # Al exportar en StreamingHttpResponse el conteo se desconoce hasta el
    # final, así que se omite y la línea final queda como cifra autoritativa
    if rows is not None:
        fields.append(f"rows={rows}")
    if skipped:
        fields.append(f"skipped={skipped}")
    fields.append(f"exported={exported}")
    if sha256:
        fields.append(f"sha256={sha256}")
    return BACKUP_PREFIX + ";".join(fields) + "\n"


def backup_end_line(rows, skipped=0, sha256=""):
    """**Construye la línea final autoritativa de un respaldo**

    Un respaldo truncado carece de esta línea o su conteo no coincide, lo que
    permite rechazarlo antes de tocar ``Elasticsearch``.

    :param rows: Renglones de datos escritos en el respaldo
    :type: int
    :param skipped: Renglones omitidos por carecer de ``l1`` o ``l2``
    :type: int
    :param sha256: Suma de verificación del payload
    :type: str
    :return: La línea final terminada en salto de línea
    :rtype: str
    """
    fields = [f"rows={rows}", f"skipped={skipped}"]
    if sha256:
        fields.append(f"sha256={sha256}")
    return BACKUP_END_PREFIX + ";".join(fields) + "\n"


def parse_backup_line(line):
    """**Analiza una línea de metadatos o final de un respaldo**

    :param line: Línea que inicia con ``#esquite-backup:`` o ``#esquite-end:``
    :type: str
    :return: ``(kind, metadata)`` donde ``kind`` es ``"header"``, ``"end"`` o
        ``None`` si la línea no es un marcador de respaldo
    :rtype: tuple
    """
    line = line.strip()
    for prefix, kind in (
        (BACKUP_PREFIX, "header"),
        (BACKUP_END_PREFIX, "end"),
    ):
        if line.startswith(prefix):
            metadata = {}
            for pair in line[len(prefix) :].split(";"):
                if not pair:
                    continue
                key, _, value = pair.partition("=")
                metadata[key.strip()] = value.strip()
            return kind, metadata
    return None, {}


def _backup_payload_lines(csv_path, markers):
    """**Genera las líneas de datos de un respaldo, sin sus marcadores**

    Las líneas de metadatos y la línea final se depositan en el diccionario
    ``markers`` (claves ``"header"`` y ``"end"``) para que el llamador las lea
    sin acumular el archivo en memoria.

    :param csv_path: Ruta al archivo ``csv`` de respaldo
    :type: Path
    :param markers: Diccionario a llenar con los marcadores encontrados
    :type: dict
    :return: Generador de líneas crudas de cabecera y datos
    :rtype: generator
    """
    with open(csv_path, "r", encoding="utf-8", newline="") as backup_file:
        for raw_line in backup_file:
            kind, parsed = parse_backup_line(raw_line)
            if kind in markers:
                markers[kind] = parsed
                continue
            yield raw_line


def read_backup_metadata(csv_path):
    """**Valida la estructura de un respaldo antes de restaurarlo**

    Verifica el salto de versión, las columnas obligatorias, que el conteo de
    renglones de la línea final coincida con los renglones presentes y, si el
    respaldo declara una suma de verificación, que el payload no esté alterado.
    Un archivo truncado se detecta aquí, no a mitad de la carga.

    Los renglones se cuentan como registros ``csv``, no como líneas físicas: un
    campo entre comillas puede contener saltos de línea. Todo el recorrido es
    por streaming, sin cargar el respaldo en memoria.

    :param csv_path: Ruta al archivo ``csv`` de respaldo
    :type: Path
    :return: ``{"version", "header", "meta", "end", "data_rows", "has_id"}``
    :rtype: dict
    :raises ValueError: Si el respaldo está truncado, corrupto o le faltan
        columnas
    """
    csv.field_size_limit(10**9)
    markers = {"header": {}, "end": {}}
    header = None
    data_rows = 0
    reader = csv.reader(
        line for line in _backup_payload_lines(csv_path, markers) if line.strip()
    )
    for position, record in enumerate(reader):
        if position == 0:
            header = [field.strip().lower() for field in record]
        else:
            data_rows += 1
    meta, end = markers["header"], markers["end"]
    if header is None:
        raise ValueError("El respaldo está vacío: no contiene cabecera.")
    try:
        version = int(meta.get("version", 1) or 1)
    except ValueError:
        raise ValueError(
            "La línea de metadatos del respaldo declara una versión inválida: "
            f"{meta.get('version')!r}."
        ) from None
    if version > BACKUP_VERSION:
        raise ValueError(
            f"El respaldo es de la versión {version} y esta versión de "
            f"Esquite soporta hasta la {BACKUP_VERSION}. Actualiza la aplicación."
        )
    missing = [field for field in BACKUP_REQUIRED_FIELDS if field not in header]
    if missing:
        raise ValueError(
            "Al respaldo le faltan columnas obligatorias: " + ", ".join(missing)
        )
    # El índice es dinámico: una columna desconocida crearía un campo nuevo con
    # el analizador equivocado, así que se rechaza antes de tocar Elasticsearch
    allowed_fields = {BACKUP_ID_FIELD} | set(
        get_index_config()["mappings"]["properties"]
    )
    unknown = [field for field in header if field not in allowed_fields]
    if unknown:
        raise ValueError(
            "El respaldo tiene columnas que no existen en el índice: "
            + ", ".join(unknown)
            + ". Configure los campos adicionales antes de restaurar."
        )
    # Un respaldo sin línea de metadatos es versión 1: se acepta sin validar el
    # conteo, porque ese formato nunca lo incluyó
    if meta:
        # En la versión 2 la línea final es la única prueba autoritativa de que
        # el archivo no llegó truncado
        if not end:
            raise ValueError(
                "El respaldo está truncado: no tiene la línea final "
                f"{BACKUP_END_PREFIX}. Vuelve a exportar los datos."
            )
        declared_rows = int(end.get("rows", -1) or -1)
        if declared_rows != data_rows:
            raise ValueError(
                "El respaldo está truncado: la línea final declara "
                f"{declared_rows} renglones y el archivo contiene {data_rows}."
            )
    digest = hashlib.sha256()
    quotes = 0
    for line in _backup_payload_lines(csv_path, {"header": {}, "end": {}}):
        digest.update(line.encode("utf-8"))
        quotes += line.count('"')
    payload_sha = digest.hexdigest()
    # Las comillas de cierre siempre aparecen en pares (los campos escapados se
    # duplican), así que una cuenta nones indica un campo cortado
    if meta and quotes % 2:
        raise ValueError(
            "El respaldo está truncado: el payload termina a mitad de un campo "
            "entre comillas."
        )
    declared_sha = end.get("sha256") or meta.get("sha256")
    if declared_sha and declared_sha != payload_sha:
        raise ValueError(
            "El respaldo está corrupto: la suma de verificación no coincide. "
            "El archivo se alteró o se transmitió a medias."
        )
    return {
        "version": version,
        "header": header,
        "meta": meta,
        "end": end,
        "data_rows": data_rows,
        "has_id": BACKUP_ID_FIELD in header,
    }


def backup_export_lines(
    es_client, index, csv_header, scroll_size=EXPORT_SCROLL_SIZE, exported=None
):
    """**Genera las líneas de un respaldo en formato v2, sin acumular nada**

    Expulsa el índice con ``scroll`` y escribe cada lote en cuanto llega, de
    modo que la memoria usada no crece con el tamaño del corpus. La primera
    línea son los metadatos, después la cabecera (con ``_id`` como primera
    columna), los renglones de datos y al final la línea autoritativa con el
    conteo y la suma de verificación.

    El conteo y el ``sha256`` solo pueden escribirse al final, así que la línea
    de metadatos no los incluye: la línea final es la cifra autoritativa.

    :param es_client: Cliente de ``Elasticsearch``
    :type: ``Elasticsearch``
    :param index: Índice a respaldar
    :type: str
    :param csv_header: Cabecera del respaldo, ya con ``_id`` como primer campo
    :type: list
    :param scroll_size: Renglones por lote de ``scroll``
    :type: int
    :param exported: Marca de tiempo ISO-8601 para la cabecera
    :type: str
    :return: Generador de líneas de texto, cada una terminada en ``\\n``
    :rtype: generator
    """
    if exported is None:
        exported = datetime.datetime.now().isoformat(timespec="seconds")
    digest = hashlib.sha256()
    buffer = _CsvLineBuffer()
    writer = csv.writer(buffer, lineterminator="\n")

    def emit(row):
        """Escribe un renglón, lo incluye en el hash y lo devuelve"""
        writer.writerow(row)
        line = buffer.pop()
        digest.update(line.encode("utf-8"))
        return line

    yield backup_metadata_line(index=index, rows=None, exported=exported)
    yield emit(list(csv_header))

    rows = 0
    skipped = 0
    scroll_id = None
    query = {"query": {"match_all": {}}}
    try:
        response = es_client.search(
            index=index, body=query, scroll="1m", size=scroll_size
        )
        while True:
            hits = response["hits"]["hits"]
            scroll_id = response.get("_scroll_id", scroll_id)
            if not hits:
                break
            for hit in hits:
                data = hit["_source"]
                if "l1" not in data or "l2" not in data:
                    LOGGER.warning(f"Linea {hit['_id']} en blanco. Se omite")
                    skipped += 1
                    continue
                row = ["" for _ in csv_header]
                row[0] = hit["_id"]
                for field, value in data.items():
                    if field in csv_header:
                        row[csv_header.index(field)] = value
                yield emit(row)
                rows += 1
            # Se avanza por lotes: si un documento se borra durante el scroll el
            # ciclo termina cuando un lote llega vacío, sin depender del total
            response = es_client.scroll(scroll_id=scroll_id, scroll="1m")
        yield backup_end_line(rows=rows, skipped=skipped, sha256=digest.hexdigest())
        LOGGER.info(f"Respaldo de {index}::renglones={rows}, omitidos={skipped}")
    finally:
        if scroll_id:
            try:
                es_client.clear_scroll(scroll_id=scroll_id)
            except Exception as e:  # noqa: BLE001 - liberar recursos es secundario
                LOGGER.warning(f"No se pudo liberar el scroll del respaldo::{e}")


def recreate_index(es_client=None, index=None, config=None):
    """**Borra el índice y lo crea de nuevo con la configuración actual**

    La restauración reemplaza el índice completo: borrar y recrear es más
    barato que ``delete_by_query`` (que escribe una tumba por documento) y
    permite hornear los ajustes de carga del restore en el índice nuevo.
    Entren medio proceso solo deja el índice inexistente hasta volver a
    restaurar, que es la recuperación de siempre.

    :param es_client: Cliente de ``Elasticsearch``, el módulo por defecto
    :type: ``Elasticsearch``
    :param index: Índice a recrear, ``settings.INDEX`` por defecto
    :type: str
    :param config: Configuración del índice, ``get_index_config()`` por defecto
    :type: dict
    """
    es_client = es_client or es
    index = index or settings.INDEX
    body = copy.deepcopy(config if config is not None else get_index_config())
    body.setdefault("settings", {}).setdefault("index", {}).update(
        RESTORE_INDEX_SETTINGS
    )
    # ``ignore_unavailable`` cubre el índice inexistente (morrer entre borrar y
    # crear de un restore anterior)
    es_client.indices.delete(index=index, ignore_unavailable=True)
    es_client.indices.create(index=index, body=body)
    LOGGER.info(f"Índice recreado::{index}")


def finalize_index(es_client=None, index=None):
    """**Revive los ajustes por defecto del índice y publica lo indexado**

    Corre al terminar una restauración. Sin esto el índice se queda con
    ``refresh_interval: -1`` de por vida: los renglones existen pero ninguna
    búsqueda los ve, y el administrador muestra el corpus vacío.

    :param es_client: Cliente de ``Elasticsearch``, el módulo por defecto
    :type: ``Elasticsearch``
    :param index: Índice a publicar, ``settings.INDEX`` por defecto
    :type: str
    """
    es_client = es_client or es
    index = index or settings.INDEX
    # ``None`` borra el ajuste personalizado y regresa al valor por defecto
    es_client.indices.put_settings(
        index=index, body={"index": {key: None for key in RESTORE_INDEX_SETTINGS}}
    )
    # El bulk no refresca: sin esta llamada la página sucesora aún vería 0
    es_client.indices.refresh(index=index)
    LOGGER.info(f"Índice publicado::{index}")


def restore_from_csv(csv_path, es_client=None, index=None):
    """**Restaura el corpus completo desde un archivo de respaldo**

    El respaldo se analiza como objeto de texto y los registros vacíos se
    descartan *después* de parsearlos: un campo entre comillas puede contener
    renglones en blanco legales y filtrar renglones físicos destruiría el
    texto. Cada registro se envía tal cual (con su ``_id`` si el respaldo lo
    declara; ``l1`` vacío es válido y sí se indexa, a diferencia de la carga
    normal de CSV).

    :param csv_path: Ruta al archivo ``csv`` de respaldo, ya validado con
        :func:`read_backup_metadata`
    :type csv_path: Path
    :param es_client: Cliente de ``Elasticsearch``, el módulo por defecto
    :type: ``Elasticsearch``
    :param index: Índice destino, ``settings.INDEX`` por defecto
    :type: str
    :return: ``(documentos, renglones, errores, pdfs)`` donde ``documentos``
        cuenta los ``document_id`` distintos del archivo, ``errores`` es la
        lista de reacciones fallidas del ``bulk`` y ``pdfs`` son los nombres de
        ``pdf_file`` que el respaldo referencia, sin duplicados
    :rtype: tuple
    """
    es_client = es_client or es
    index = index or settings.INDEX
    csv.field_size_limit(10**9)
    markers = {"header": {}, "end": {}}
    # Se cuentan documentos y renglones al generar las acciones: las reacciones
    # del bulk no devuelven el ``_source``, así que ahí no están los datos
    document_ids = set()
    pdf_names = set()
    sent_rows = 0

    def actions():
        nonlocal sent_rows
        # ``_backup_payload_lines`` ya retira los marcadores; aquí solo se
        # descartan registros vacíos después de parsearlos
        records = csv.reader(_backup_payload_lines(csv_path, markers))
        header = None
        for record in records:
            if not record:
                continue
            if header is None:
                header = [field.strip().lower() for field in record]
                continue
            doc = dict(zip(header, record))
            if doc.get("variant"):
                doc["variant"] = doc["variant"].strip()
            row_id = doc.pop(BACKUP_ID_FIELD, None)
            action = {"_op_type": "index", "_index": index}
            # Sin columna ``_id`` (versión 1) Elasticsearch asigna id: el
            # índice se recrea en cada restore, así que converger no
            # depende del id
            if row_id:
                action["_id"] = row_id
            action.update(doc)
            sent_rows += 1
            if doc.get("document_id"):
                document_ids.add(doc["document_id"])
            if doc.get("pdf_file"):
                pdf_names.add(os.path.basename(doc["pdf_file"]))
            yield action

    success, errors = bulk(
        es_client,
        actions(),
        chunk_size=RESTORE_BULK_CHUNK_SIZE,
        request_timeout=60,
        raise_on_error=False,
        stats_only=False,
    )
    lines = sent_rows
    if markers["end"]:
        # Con la línea final autoritativa la cuenta del payload es exacta; sin
        # ella (v1) los renglones omitidos por el bulk quedan fuera
        lines = int(markers["end"].get("rows", lines) or lines)
    # ``stats_only=False`` produce una lista; se normaliza por si el helper
    # cambia y devuelve solo conteos
    if not isinstance(errors, list):
        errors = [] if not errors else [{"error": str(errors)}]
    error_count = len(errors)
    LOGGER.info(
        f"Restauración de {index}::renglones={lines}, indexados={success}, "
        f"errores={error_count}"
    )
    return len(document_ids), lines, errors, pdf_names
