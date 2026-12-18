import csv
import datetime
import logging
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.http import (
    HttpResponseRedirect,
    StreamingHttpResponse,
)
from django.shortcuts import render
from django.urls import reverse
from elasticsearch import Elasticsearch
from elasticsearch import exceptions as es_exceptions

from searcher.helpers import data_processor, get_variants, query_kreator

from .forms import (
    AddDocumentDataForm,
    DocumentEditForm,
    NewDocumentForm,
    RestoreDocumentForm,
)
from .helpers import (
    BACKUP_ID_FIELD,
    backup_export_lines,
    check_extra_fields,
    csv_reader,
    csv_uploader,
    finalize_index,
    get_corpus_info,
    get_document_info,
    get_index_config,
    pdf_uploader,
    read_backup_metadata,
    recreate_index,
    restore_from_csv,
    save_csv_temporarily,
    update_config,
)

LOGGER = logging.getLogger(__name__)

# Cliente de `elasticsearch`
es = Elasticsearch([settings.ELASTIC_URL])


def list_docs(request):
    """
    **Esta vista muestra todos los documentos que conforman el corpus
    paralelo**

    * `:param request:` Objeto *HttpRequets* para pasar el estado de la app a
        través del sistema
    * `:type:` *HttpRequest*
    * `:return:` Lista de documentos del corpus con acciones por documento
    """
    # Errores en las variables de entorno del proyecto
    if settings.WRONG_CONFIGS["error"]:
        msg = "Configuraciones necesarias para sitio no se encuentran en \
        el archivo <code>env.yaml</code>."
        str_fields = ", ".join(settings.WRONG_CONFIGS["error"])
        msg += f" Modifica los campos: {str_fields} o ejecuta el asistente \
            <code>wizard.py</code>."
        messages.error(request, msg)
        conf_docs_link = (
            "https://esquite.readthedocs.io/es/latest/wizard.html#configuraciones"
        )
        messages.info(
            request, f"TIP: Revisar la documentación <a href='{conf_docs_link}'>aqui<a>"
        )
    if "COLORS" in settings.WRONG_CONFIGS["warn"]:
        messages.warning(
            request,
            "Los colores del proyecto no fueron \
                         configurados",
        )
    total, docs = get_corpus_info(request)
    variants = get_variants()
    del variants["status"]
    LOGGER.info("Total::{}".format(total))
    return render(
        request,
        "corpus-admin/docs-list.html",
        {"total": total, "docs": docs, "variants": variants},
    )


def new_doc(request):
    """
    **Vista que muestra el formulario para cargar nuevos documentos al
    corpus**

    Vista encargada de mostrar el formulario para agregar nuevo
    documentos al corpus. El documento se compone de archivo `CSV`
    alineado, PDF como portada del corpus y el nombre del archivo. En
    caso de éxito al subir el documento se redirige a la lista de
    documentos.

    * `:param request:` Objeto *HttpRequets* para pasar el estado de la app a
        través del sistema
    * `:type:` *HttpRequest*
    * `:return:` Vista con formulario para nuevos documentos
    """
    if request.method == "POST":
        form = NewDocumentForm(request.POST, request.FILES)
        if form.is_valid():
            data_form = form.cleaned_data
            csv_file = data_form["csv"]
            pdf_file = data_form["pdf"]
            # TODO: Mejorar validaciones de archivos
            if not csv_file.name.lower().endswith(".csv"):
                messages.error(
                    request, "El archivo de datos debe ser en formato <code>.csv</code>"
                )
                return render(request, "corpus-admin/new-doc.html", {"form": form})
            if not pdf_file.name.lower().endswith(".pdf"):
                messages.error(
                    request,
                    "El archivo de portada debe ser un formato <code>.pdf</code>",
                )
                return render(request, "corpus-admin/new-doc.html", {"form": form})

            # Writing temp file on disk for better performance
            csv_tmp_path = save_csv_temporarily(data_form["csv"])
            if not csv_tmp_path:
                messages.error(
                    request, "Error al procesar el archivo CSV en el servidor."
                )
                return render(request, "corpus-admin/new-doc.html", {"form": form})

            # Definido antes del try para que finally siempre pueda leerlo
            extra_fields = False
            try:
                # Reading from file
                header, csv_file = csv_reader(csv_tmp_path)
                pdf_name = pdf_uploader(pdf_file, pdf_file.name)
                extra_fields = check_extra_fields(header)
                if extra_fields:
                    pre_rows = []
                    # TODO checar una biblioteca que maneje mejor los csv
                    for row in csv.reader(
                        csv_file.split("\n"),
                        delimiter=",",
                        quotechar='"',
                    ):
                        if row:
                            pre_rows.append([text.strip() for text in row])
                    total_lines = len(pre_rows)
                    notification = (
                        f"Detectamos los campos adicionales: {', '.join(extra_fields)}"
                    )
                    messages.warning(request, notification)
                    return render(
                        request,
                        "corpus-admin/extra-fields.html",
                        {
                            "fields": extra_fields,
                            "doc_name": data_form["nombre"],
                            "pdf_file": pdf_name,
                            "total_lines": total_lines,
                            "preview_lines": pre_rows[:5],
                            "header": header,
                            "csv_file_name": csv_tmp_path,
                        },
                    )
                # Upload the csv file as usual
                else:
                    lines = csv_uploader(csv_tmp_path, data_form["nombre"], pdf_name)
                    # TODO: Checar si existe el archivo antes de subirlo
                    notification = (
                        "El documento <b>"
                        + data_form["nombre"]
                        + "</b> fue guardado correctamente. <b>"
                        + str(lines)
                        + " líneas</b> agregadas al corpus."
                    )
                    messages.add_message(request, messages.INFO, notification)
                    return HttpResponseRedirect("/corpus-admin/new/")
            except ValueError as e:
                messages.error(request, f"El archivo CSV no es válido: {e}")
                return render(request, "corpus-admin/new-doc.html", {"form": form})
            finally:
                # Borrando el archivo csv temporal creado
                if not extra_fields and csv_tmp_path and csv_tmp_path.exists():
                    csv_tmp_path.unlink()
        else:
            if "nombre" in form.errors:
                form.fields["nombre"].widget.attrs["class"] += " is-invalid"
            else:
                form.fields["nombre"].widget.attrs["class"] += " is-valid"
            messages.error(request, "Llena todos los campos")
            return render(request, "corpus-admin/new-doc.html", {"form": form})
    else:
        form = NewDocumentForm()
        return render(request, "corpus-admin/new-doc.html", {"form": form})


def doc_preview(request, _id):
    """**Vista que muestra el contenido de un documento particular**

    Muestra los renglones alineados que componen un documento en
    particular del corpus. Cada renglon tiene dos acciones, eliminar y
    editar.

    * `:param request:` Objeto *HttpRequets* para pasar el estado de la app a
        través del sistema
    * `:type:` *HttpRequest*
    * `:param _id:` identificador del documento a visualizar
    * `:type:` *str*
    * `:return:` Contenido de un documento
    """
    query = query_kreator("document_id:" + _id)
    # TODO: Agregar exception de error de conexion
    # TODO: Parece que esto devuelve solo 10k renglones. Solucionar
    r = es.search(index=settings.INDEX, body=query)
    corpus = data_processor(r["hits"], "NONE", "")
    data = r["hits"]["hits"][0]["_source"]
    name = data["document_name"]
    doc = get_document_info(_id)
    file = doc["file"]
    # TODO: Refactor variants across the backend
    current_variants = get_variants()
    if len(current_variants) == 1:
        current_variants = {}
    # TODO: Make a function for this
    mappings = es.indices.get_mapping(index=settings.INDEX)
    del mappings[settings.INDEX]["mappings"]["properties"]["document_id"]
    del mappings[settings.INDEX]["mappings"]["properties"]["pdf_file"]
    del mappings[settings.INDEX]["mappings"]["properties"]["document_name"]
    fields = list(mappings[settings.INDEX]["mappings"]["properties"].keys())
    # Ordening fields
    fields.insert(0, fields.pop(fields.index("l1")))
    fields.insert(1, fields.pop(fields.index("l2")))
    if "variant" in fields:
        fields.insert(2, fields.pop(fields.index("variant")))
    else:
        LOGGER.warning(
            "'variant' field not found in DB mappings. Consider update schema"
        )
    return render(
        request,
        "corpus-admin/doc-preview.html",
        {
            "doc_data": corpus,
            "doc_name": name,
            "doc_file": file,
            "total": len(corpus),
            "id": _id,
            "total_variants": len(current_variants),
            "fields": fields,
        },
    )


def doc_edit(request, _id):
    """
    **Vista que muestra el formulario para editar el nombre y pdf de un
    documento**

    * `:param request:` Objeto *HttpRequets* para pasar el estado de la app a
        través del sistema
    * `:type:` *HttpRequest*
    * `:param _id:` Identificador de documento
    * `:type:` *str*
    * `:return:` Formulario para editar el nombre y pdf de un documento
    """
    if request.method == "POST":
        form = DocumentEditForm(request.POST, request.FILES)
        if form.is_valid():
            data_form = form.cleaned_data
            # Script que se ejecutara en Elasticsearch
            if data_form["nombre"] != "":
                doc_name = data_form["nombre"]
                set_name = f"ctx._source.put('document_name', '{doc_name}');"
                notification = f"""El documento <b>{_id}</b> cambió el nombre
                a <b>{doc_name}</b>."""
                messages.add_message(request, messages.WARNING, notification)
            else:
                set_name = ""
            if data_form["pdf"] is not None:
                pdf_name = pdf_uploader(data_form["pdf"], data_form["pdf"].name)
                set_file = f"ctx._source.put('pdf_file', '{pdf_name}');"
                notification = f"""El archivo del documento <b>{_id}</b> PDF
                cambió a <b>{pdf_name}</b>."""
                messages.add_message(request, messages.WARNING, notification)
            else:
                set_file = ""
            if set_file or set_name:
                update_rules = {
                    "script": {"source": set_name + set_file, "lang": "painless"},
                    "query": {"term": {"document_id": _id}},
                }
                es.update_by_query(index=settings.INDEX, body=update_rules)
                return HttpResponseRedirect("/corpus-admin/")
            else:
                notification = (
                    "Se debe modificar <b>al menos un campo</b>. "
                    "Documento sin cambios :("
                )
                messages.add_message(request, messages.WARNING, notification)
                return HttpResponseRedirect("/corpus-admin/edit/" + _id)
    else:
        form = DocumentEditForm()
        doc = get_document_info(_id)
        return render(
            request,
            "corpus-admin/doc-edit.html",
            {"form": form, "doc_name": doc["name"], "doc_file": doc["file"], "id": _id},
        )


def add_doc_data(request, _id):
    """
    **Vista que muestra un formulario para añadir líneas a un documento
    existente**

    * `:param request:` Objeto *HttpRequets* para pasar el estado de la app a
        través del sistema
    * `:type:` *HttpRequest*
    * `:param _id:` identificador del documento a visualizar
    * `:type:` *str*
    * `:return:` Formulario para agregar líneas a un documento existente
    """
    if request.method == "POST":
        form = AddDocumentDataForm(request.POST, request.FILES)
        if form.is_valid():
            data_form = form.cleaned_data
            doc = get_document_info(_id)
            save_csv_temporarily(data_form["csv"])
            # TODO: Check extra fields
            lines = csv_uploader(data_form["csv"].name, doc["name"], doc["file"], _id)
            notification = (
                "El documento <b>"
                + doc["name"]
                + "</b> fue actualizado correctamente. <b>"
                + str(lines)
                + " líneas</b> agregadas."
            )
            messages.add_message(request, messages.INFO, notification)
            return HttpResponseRedirect("/corpus-admin/")
    else:
        form = AddDocumentDataForm()
        doc = get_document_info(_id)
        return render(
            request,
            "corpus-admin/add-rows.html",
            {"form": form, "doc_name": doc["name"], "doc_file": doc["file"], "id": _id},
        )


def delete_doc(request):
    """**Vista encargada de eliminar documentos del corpus**

    * `:param request:` Objeto *HttpRequets* para pasar el estado de la app a
        través del sistema
    * `:type:` *HttpRequest*
    """
    # TODO: Agregar excepcion cuando haya error de conexion
    if request.method == "POST":
        document_id = request.POST.get("doc_id")
        query = {"query": {"term": {"document_id": document_id}}}
        r = es.delete_by_query(index=settings.INDEX, body=query, refresh=True)
        LOGGER.debug("# lineas borradas::{}".format(r["deleted"]))
        notification = f"{r['deleted']} líneas borradas de {document_id}"
        messages.info(request, notification)
        return HttpResponseRedirect("/corpus-admin/")


def restore_docs(request):
    """**Vista que restaura el corpus desde un respaldo**

    El respaldo reemplaza el índice completo: el ``csv`` se guarda y se valida
    por completo *antes* de borrar nada, así que cualquier error de datos se
    reporta con el corpus intacto. Los PDF se guardan por su nombre porque el
    respaldo los referencia sin guardar sus bytes.

    Si la restauración se interrumpe, volver a subir el mismo archivo es la
    recuperación: converge al mismo conteo de renglones.

    * `:param request:` Objeto *HttpRequets* para pasar el estado de la app a
        través del sistema
    * `:type:` *HttpRequest*
    """
    total, _ = get_corpus_info(request)
    form = RestoreDocumentForm(request.POST or None, request.FILES or None)

    def render_form():
        return render(
            request,
            "corpus-admin/restore-docs.html",
            {"form": form, "total": total, "index": settings.INDEX},
        )

    if request.method == "POST":
        if not form.is_valid():
            messages.error(request, "Selecciona el archivo de respaldo")
            return render_form()
        csv_file = form.cleaned_data["csv"]
        # MultipleFileField ya analizó todos los archivos seleccionados
        pdf_files = form.cleaned_data["pdfs"]
        if not csv_file.name.lower().endswith(".csv"):
            messages.error(
                request, "El archivo de respaldo debe ser en formato <code>.csv</code>"
            )
            return render_form()
        for pdf in pdf_files:
            if not pdf.name.lower().endswith(".pdf"):
                messages.error(
                    request, f"<b>{pdf.name}</b> no es un archivo <code>.pdf</code>"
                )
                return render_form()
        csv_tmp_path = save_csv_temporarily(csv_file)
        if not csv_tmp_path:
            messages.error(request, "Error al procesar el archivo CSV en el servidor.")
            return render_form()
        try:
            # Validar antes de tocar Elasticsearch: un respaldo truncado o
            # corrupto se rechaza con el corpus intacto
            try:
                info = read_backup_metadata(csv_tmp_path)
            except ValueError as e:
                messages.error(request, str(e))
                return render_form()
            for pdf in pdf_files:
                # El respaldo referencia los PDF por su nombre exacto: hay que
                # sobrescribir, un sufijo dejaría el enlace huérfano
                pdf_uploader(pdf, pdf.name, overwrite=True)
            recreate_index()
            docs, rows, errors, pdf_names = restore_from_csv(csv_tmp_path)
            # Publicar: sin esto el índice se queda en refresh_interval -1 y
            # la siguiente página muestra 0 documentos
            finalize_index()
            notification = (
                f"Respaldo restaurado: <b>{docs}</b> documentos y <b>{rows}</b> "
                "renglones."
            )
            skipped = int(info["end"].get("skipped", 0) or 0)
            if skipped:
                notification += f" <b>{skipped}</b> renglones se omitieron al exportar."
            messages.success(request, notification)
            # El respaldo referencia los PDF por nombre: si no estan en media/
            # los enlaces quedaran rotos hasta subirlos
            media_root = Path(settings.BASE_DIR + settings.MEDIA_ROOT)
            missing = sorted(
                name for name in pdf_names if not (media_root / name).exists()
            )
            if missing:
                shown = ", ".join(f"<b>{name}</b>" for name in missing[:10])
                if len(missing) > 10:
                    shown += f" y {len(missing) - 10} más"
                messages.warning(
                    request,
                    f"Faltan <b>{len(missing)}</b> archivos PDF referenciados "
                    f"por el respaldo: {shown}. Los enlaces no funcionarán hasta "
                    "subirlos con el mismo nombre (puedes usar el botón Editar o "
                    "restaurar otra vez incluyéndolos).",
                )
            if errors:
                messages.warning(
                    request,
                    f"<b>{len(errors)}</b> renglones no se pudieron indexar. "
                    "Revisa el log del servidor.",
                )
            return HttpResponseRedirect(reverse("list-docs"))
        except es_exceptions.ConnectionError:
            messages.error(
                request,
                "No se pudo conectar a Elasticsearch durante la restauración. "
                "Vuelve a subir el mismo respaldo para recuperarla.",
            )
            return render_form()
        finally:
            if csv_tmp_path and csv_tmp_path.exists():
                csv_tmp_path.unlink()
    return render_form()


def export_data(request):
    """**Vista que exporta la base de datos completa del índice**

    Vista llamada desde el botón de *exportar* en el administrador del corpus.
    Se genera un respaldo de la base de datos en formato ``csv`` con el que se
    puede restaurar en otro índice de Elasticsearch.

    El respaldo es de la versión 2: una línea de metadatos, la cabecera con la
    columna ``_id`` de Elasticsearch como primer campo, un renglón por
    documento y una línea final con el conteo de renglones y la suma de
    verificación. El ``_id`` es lo que permite restaurar sin duplicar datos y
    la línea final permite detectar un archivo truncado antes de restaurarlo.

    Los datos se transmiten lote por lote conforme llegan de ``scroll``, así
    que la memoria consumida no crece con el tamaño del corpus.

    * `:param request:` Objeto *HttpRequets* para pasar el estado de la app a
        través del sistema
    * `:type:` *HttpRequest*
    """
    project_name = settings.NAME
    date = datetime.datetime.now()
    format_date = date.strftime("%d-%m-%Y")
    mappings = es.indices.get_mapping(index=settings.INDEX)
    # El ``_id`` de Elasticsearch va primero: sin él un restore solo puede
    # appendear renglones y cada restauración duplica el corpus
    csv_header = [BACKUP_ID_FIELD] + list(
        mappings[settings.INDEX]["mappings"]["properties"].keys()
    )
    # El cuerpo se transmite por lotes desde `scroll`, no se acumula en memoria
    response = StreamingHttpResponse(
        backup_export_lines(es, settings.INDEX, csv_header),
        content_type="text/csv",
    )
    response["Content-Disposition"] = (
        f"attachment;filename={project_name}-bkp-{format_date}.csv"
    )
    return response


def extra_fields(request, csv_file_name, document_name, pdf_file_name):
    """Configura los campos extra detectados en un ``CSV``

    :param request: Objeto ``HttpRequets`` de Django
    :type request: HttpRequest
    :param csv_file_name: Nombre del archivo ``csv``
    :type csv_file_name: str
    :param document_name: Nombre del documento
    :type document_name: str
    :param pdf_file_name: Nombre del archivo ``pdf``
    :type pdf_file_name: str
    :return: Redirecciona a la vista de nuevo documento
    :rtype: None
    """
    if request.method == "POST":
        has_extra_fields = False
        if "config-fields-switch" in request.POST:
            data = dict(request.POST)
            del data["config-fields-switch"]
            del data["csrfmiddlewaretoken"]
            configs = get_index_config()
            for field, field_type in data.items():
                configs["mappings"]["properties"][field] = {"type": field_type[0]}
            try:
                es.indices.put_mapping(body=configs["mappings"], index=settings.INDEX)
            except es_exceptions.RequestError as e:
                messages.error(request, "Error al configurar índice :(")
                messages.error(request, e)
            new_mappings = es.indices.get_mapping(index=settings.INDEX)
            configs["mappings"] = new_mappings[settings.INDEX]["mappings"]
            update_config(configs)
            has_extra_fields = True
            messages.add_message(
                request,
                messages.SUCCESS,
                f"Los campos extra <b>\
                                 {', '.join(data.keys())}\
                                 </b>fueron configurados exitosamente",
            )
        # Upload document as usual
        lines = csv_uploader(
            csv_file_name, document_name, pdf_file_name, extra_fields=has_extra_fields
        )
        notification = (
            "El documento <b>"
            + document_name
            + "</b> fue guardado correctamente. <b>"
            + str(lines)
            + " líneas</b> agregadas al corpus."
        )
        messages.add_message(request, messages.INFO, notification)
        return HttpResponseRedirect("/corpus-admin/new/")
    else:
        return HttpResponseRedirect("/corpus-admin/new/")
