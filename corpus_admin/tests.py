import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import cast
from unittest import mock

from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from django.test import Client, SimpleTestCase, override_settings
from django.urls import reverse

from corpus_admin import helpers, views
from corpus_admin.forms import RestoreDocumentForm
from corpus_admin.helpers import (
    backup_end_line,
    backup_export_lines,
    backup_metadata_line,
    check_extra_fields,
    csv_reader,
    header_normalizer,
    parse_backup_line,
    pdf_uploader,
    read_backup_metadata,
    recreate_index,
    restore_from_csv,
)


class FakeElasticsearch:
    """Cliente de ``Elasticsearch`` simulado para probar el respaldo

    Devuelve el corpus en lotes por ``scroll`` y registra las llamadas para
    verificar que el scroll se libera.
    """

    def __init__(self, hits, batches=None, total=None):
        self.hits = hits
        self.batch_size = batches or len(hits) or 1
        self.total = len(hits) if total is None else total
        self.scroll_id = "scroll-1"
        self.calls = {"search": 0, "scroll": 0, "clear_scroll": 0}
        self._pos = 0

    def search(self, index, body, scroll, size):
        self.calls["search"] += 1
        batch = self.hits[: self.batch_size]
        self._pos = len(batch)
        return self._response(batch)

    def scroll(self, scroll_id, scroll):
        self.calls["scroll"] += 1
        batch = self.hits[self._pos : self._pos + self.batch_size]
        self._pos += len(batch)
        self.scroll_id = f"scroll-{self.calls['scroll'] + 1}"
        return self._response(batch)

    def clear_scroll(self, scroll_id):
        self.calls["clear_scroll"] += 1

    def _response(self, batch):
        return {
            "_scroll_id": self.scroll_id,
            "hits": {"total": {"value": self.total}, "hits": batch},
        }


def hit(_id, **fields):
    return {"_id": _id, "_source": fields}


HEADER = [
    "_id",
    "document_id",
    "document_name",
    "l1",
    "l2",
    "pdf_file",
    "variant",
]


def export_to_file(es_client, index="default", header=None, **kwargs):
    lines = list(backup_export_lines(es_client, index, header or HEADER, **kwargs))
    tmp = tempfile.NamedTemporaryFile(
        "w", suffix=".csv", delete=False, encoding="utf-8", newline=""
    )
    tmp.write("".join(lines))
    tmp.close()
    return Path(tmp.name), "".join(lines)


class BackupFormatTests(unittest.TestCase):
    def test_metadata_line_format(self):
        line = backup_metadata_line(
            index="default", rows=3, exported="2026-12-15T10:00:00", sha256="ab12"
        )
        kind, meta = parse_backup_line(line)
        self.assertEqual(kind, "header")
        self.assertEqual(meta["version"], "2")
        self.assertEqual(meta["index"], "default")
        self.assertEqual(meta["rows"], "3")
        self.assertEqual(meta["sha256"], "ab12")

    def test_rows_omitted_from_header_when_streaming(self):
        line = backup_metadata_line(
            index="default", rows=None, exported="2026-12-15T10:00:00"
        )
        _, meta = parse_backup_line(line)
        self.assertNotIn("rows", meta)

    def test_end_line_format(self):
        kind, meta = parse_backup_line(backup_end_line(rows=5, skipped=1))
        self.assertEqual(kind, "end")
        self.assertEqual(meta["rows"], "5")
        self.assertEqual(meta["skipped"], "1")

    def test_plain_data_line_is_not_a_marker(self):
        self.assertEqual(parse_backup_line('a,b,"c"')[0], None)


class BackupExportTests(unittest.TestCase):
    def test_export_has_header_footer_and_id_column(self):
        client = FakeElasticsearch(
            [
                hit("id1", document_id="d1", document_name="Doc", l1="a", l2="b"),
                hit("id2", document_id="d1", document_name="Doc", l1="c", l2="d"),
            ]
        )
        path, text = export_to_file(client)
        try:
            lines = text.splitlines()
            self.assertTrue(lines[0].startswith("#esquite-backup:"))
            self.assertEqual(lines[1], ",".join(HEADER))
            self.assertTrue(lines[-1].startswith("#esquite-end:rows=2"))
            self.assertIn("_id", lines[1])
            self.assertTrue(lines[2].startswith("id1,"), lines[2])
            self.assertTrue(lines[3].startswith("id2,"), lines[3])
        finally:
            path.unlink()

    def test_export_roundtrips_through_metadata_reader(self):
        client = FakeElasticsearch(
            [
                hit("id1", document_id="d1", document_name="Doc", l1="a", l2="b"),
                hit("id2", document_id="d2", document_name="Doc2", l1="c", l2="d"),
                hit("id3", document_id="d2", document_name="Doc2", l1="e", l2="f"),
            ]
        )
        path, _ = export_to_file(client)
        try:
            info = read_backup_metadata(path)
            self.assertEqual(info["version"], 2)
            self.assertTrue(info["has_id"])
            self.assertEqual(info["data_rows"], 3)
            self.assertEqual(info["end"]["rows"], "3")
        finally:
            path.unlink()

    def test_multi_batch_export_terminates_and_releases_scroll(self):
        client = FakeElasticsearch(
            [
                hit(f"id{i}", document_id="d1", document_name="D", l1=f"a{i}", l2="b")
                for i in range(5)
            ],
            batches=2,
        )
        path, text = export_to_file(client)
        try:
            self.assertIn("#esquite-end:rows=5", text)
            self.assertEqual(read_backup_metadata(path)["data_rows"], 5)
            # 5 renglones en lotes de 2 -> 3 llamadas a scroll y se libera el scroll
            self.assertEqual(client.calls["scroll"], 3)
            self.assertEqual(client.calls["clear_scroll"], 1)
        finally:
            path.unlink()

    def test_loop_terminates_when_total_shrinks_mid_scroll(self):
        # Un documento borrado durante el scroll: el total declarado ya no
        # coincide. El ciclo debe terminar con el lote vacío, no colgarse
        client = FakeElasticsearch(
            [
                hit("id1", document_id="d1", document_name="D", l1="a", l2="b"),
                hit("id2", document_id="d1", document_name="D", l1="c", l2="d"),
            ],
            batches=1,
            total=99,
        )
        path, text = export_to_file(client)
        try:
            self.assertIn("#esquite-end:rows=2", text)
        finally:
            path.unlink()

    def test_rows_without_l1_or_l2_are_counted_as_skipped(self):
        client = FakeElasticsearch(
            [
                hit("id1", document_id="d1", document_name="D", l1="a", l2="b"),
                hit("id2", document_id="d1", document_name="D", l1="a"),
            ]
        )
        _, text = export_to_file(client)
        self.assertIn("#esquite-end:rows=1;skipped=1", text)

    def test_embedded_newlines_survive_the_export(self):
        client = FakeElasticsearch(
            [
                hit(
                    "id1",
                    document_id="d1",
                    document_name="D",
                    l1="line A\nline B",
                    l2="otomi A\notomi B",
                )
            ]
        )
        path, _ = export_to_file(client)
        try:
            info = read_backup_metadata(path)
            self.assertEqual(info["data_rows"], 1)
            payload = path.read_text(encoding="utf-8")
            self.assertIn('"line A\nline B"', payload)
        finally:
            path.unlink()

    def test_quoted_fields_are_not_split(self):
        client = FakeElasticsearch(
            [
                hit(
                    "id1",
                    document_id="d1",
                    document_name="D",
                    l1='texto, con coma "y comillas"',
                    l2="b",
                )
            ]
        )
        path, _ = export_to_file(client)
        try:
            self.assertEqual(read_backup_metadata(path)["data_rows"], 1)
        finally:
            path.unlink()

    def test_sha256_matches_payload(self):
        client = FakeElasticsearch(
            [hit("id1", document_id="d1", document_name="D", l1="a", l2="b")]
        )
        path, text = export_to_file(client)
        try:
            payload = "".join(text.splitlines(keepends=True)[1:-1])
            declared = text.splitlines(keepends=True)[-1]
            declared = parse_backup_line(declared)[1]["sha256"]
            self.assertEqual(hashlib.sha256(payload.encode()).hexdigest(), declared)
            # La lectura valida la suma sin lanzar
            read_backup_metadata(path)
        finally:
            path.unlink()


class BackupValidationTests(unittest.TestCase):
    def write(self, text):
        tmp = tempfile.NamedTemporaryFile(
            "w", suffix=".csv", delete=False, encoding="utf-8", newline=""
        )
        tmp.write(text)
        tmp.close()
        return Path(tmp.name)

    V1 = (
        "document_id,document_name,l1,l2,pdf_file,variant\n"
        "d1,D,a,b,x.pdf,nci\n"
        "d2,D2,c,d,y.pdf,nhe\n"
    )

    def test_v1_backup_is_accepted_without_footer(self):
        path = self.write(self.V1)
        try:
            info = read_backup_metadata(path)
            self.assertEqual(info["version"], 1)
            self.assertFalse(info["has_id"])
            self.assertEqual(info["data_rows"], 2)
        finally:
            path.unlink()

    def test_truncated_v2_missing_footer_is_rejected(self):
        client = FakeElasticsearch(
            [
                hit("id1", document_id="d1", document_name="D", l1="a", l2="b"),
                hit("id2", document_id="d1", document_name="D", l1="c", l2="d"),
            ]
        )
        path, text = export_to_file(client)
        try:
            truncated = text.split("#esquite-end:")[0]
            path.write_text(truncated, encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                read_backup_metadata(path)
            self.assertIn("truncado", str(ctx.exception))
        finally:
            path.unlink()

    def test_truncated_v2_row_count_mismatch_is_rejected(self):
        client = FakeElasticsearch(
            [
                hit("id1", document_id="d1", document_name="D", l1="a", l2="b"),
                hit("id2", document_id="d1", document_name="D", l1="c", l2="d"),
            ]
        )
        path, text = export_to_file(client)
        try:
            body, footer = text.rsplit("#esquite-end:", 1)
            # Se pierde el último renglón de datos, la línea final no cambia
            body = body.rstrip("\n").rsplit("\n", 1)[0] + "\n"
            path.write_text(body + "#esquite-end:" + footer, encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                read_backup_metadata(path)
            self.assertIn("truncado", str(ctx.exception))
        finally:
            path.unlink()

    def test_missing_required_column_is_rejected(self):
        path = self.write("document_id,l1\n d1,a\n")
        try:
            with self.assertRaises(ValueError) as ctx:
                read_backup_metadata(path)
            self.assertIn("obligatorias", str(ctx.exception))
        finally:
            path.unlink()

    def test_future_version_is_rejected(self):
        path = self.write("#esquite-backup:version=99;index=default;rows=0\n" + self.V1)
        try:
            with self.assertRaises(ValueError) as ctx:
                read_backup_metadata(path)
            self.assertIn("99", str(ctx.exception))
        finally:
            path.unlink()

    def test_empty_file_is_rejected(self):
        path = self.write("")
        try:
            with self.assertRaises(ValueError):
                read_backup_metadata(path)
        finally:
            path.unlink()

    def test_corrupted_payload_is_rejected(self):
        client = FakeElasticsearch(
            [hit("id1", document_id="d1", document_name="D", l1="a", l2="b")]
        )
        path, text = export_to_file(client)
        try:
            lines = text.splitlines(keepends=True)
            lines[2] = lines[2].replace(",a,", ",Z,")  # dato alterado
            path.write_text("".join(lines), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                read_backup_metadata(path)
            self.assertIn("corrupto", str(ctx.exception))
        finally:
            path.unlink()


class FakeIndices:
    """Registro de llamadas a ``indices`` para probar la recreación"""

    def __init__(self):
        self.calls = []

    def delete(self, **kwargs):
        self.calls.append(("delete", kwargs))

    def create(self, **kwargs):
        self.calls.append(("create", kwargs))

    def put_settings(self, **kwargs):
        self.calls.append(("put_settings", kwargs))

    def refresh(self, **kwargs):
        self.calls.append(("refresh", kwargs))


class FakeClient:
    def __init__(self):
        self.indices = FakeIndices()


def fake_bulk(record):
    """Sustituto de ``bulk`` que guarda las acciones y las cuenta"""

    def bulk(es_client, actions, **kwargs):
        record["actions"] = list(actions)
        record["kwargs"] = kwargs
        return len(record["actions"]), []

    return bulk


class RestoreTests(unittest.TestCase):
    def export(self, hits, **kwargs):
        client = FakeElasticsearch(hits, **kwargs)
        path, _ = export_to_file(client)
        self.addCleanup(path.unlink)
        return path

    def test_restore_sends_ids_strips_variant_and_counts_documents(self):
        path = self.export(
            [
                hit(
                    "id1",
                    document_id="d1",
                    document_name="D",
                    l1="a",
                    l2="b",
                    variant=" nci ",
                    pdf_file="a.pdf",
                ),
                hit(
                    "id2",
                    document_id="d1",
                    document_name="D",
                    l1="c",
                    l2="d",
                    variant="nci",
                    pdf_file="a.pdf",
                ),
                hit(
                    "id3",
                    document_id="d2",
                    document_name="D2",
                    l1="e",
                    l2="f",
                    variant="",
                    pdf_file="b.pdf",
                ),
            ]
        )
        record = {}
        with mock.patch.object(helpers, "bulk", fake_bulk(record)):
            docs, lines, errors, pdfs = restore_from_csv(path, es_client=FakeClient())
        self.assertEqual((docs, lines, errors), (2, 3, []))
        self.assertEqual(pdfs, {"a.pdf", "b.pdf"})
        actions = record["actions"]
        self.assertEqual([a["_id"] for a in actions], ["id1", "id2", "id3"])
        self.assertEqual([a["variant"] for a in actions], ["nci", "nci", ""])
        self.assertTrue(all(a["_index"] == "default" for a in actions))
        knobs = record["kwargs"]
        self.assertEqual(knobs["chunk_size"], 500)
        self.assertFalse(knobs["raise_on_error"])
        self.assertFalse(knobs["stats_only"])

    def test_v1_restore_lets_elasticsearch_assign_ids(self):
        path = self.export(
            [hit("id1", document_id="d1", document_name="D", l1="a", l2="b")]
        )
        text = path.read_text(encoding="utf-8")
        # Respaldo v1: sin línea de metadatos y sin columna ``_id``
        lines = [ln for ln in text.splitlines(keepends=True) if not ln.startswith("#")]
        lines[0] = lines[0][len("_id,") :]
        data = [ln[ln.index(",") + 1 :] for ln in lines[1:]]
        path.write_text(lines[0] + "".join(data), encoding="utf-8")
        record = {}
        with mock.patch.object(helpers, "bulk", fake_bulk(record)):
            docs, rows, _, _ = restore_from_csv(path, es_client=FakeClient())
        self.assertEqual((docs, rows), (1, 1))
        self.assertNotIn("_id", record["actions"][0])

    def test_blank_line_inside_quoted_field_survives_restore(self):
        # La regla de parseo: descartar registros vacíos DESPUÉS de parsear,
        # nunca filtrar renglones físicos antes
        path = self.export(
            [
                hit(
                    "id1",
                    document_id="d1",
                    document_name="D",
                    l1="parrafo uno\n\nparrafo dos",
                    l2="b",
                )
            ]
        )
        record = {}
        with mock.patch.object(helpers, "bulk", fake_bulk(record)):
            restore_from_csv(path, es_client=FakeClient())
        self.assertEqual(record["actions"][0]["l1"], "parrafo uno\n\nparrafo dos")

    def test_invalid_version_marker_raises_spanish_error(self):
        tmp = tempfile.NamedTemporaryFile(
            "w", suffix=".csv", delete=False, encoding="utf-8", newline=""
        )
        tmp.write(
            "#esquite-backup:version=beta;index=default\n"
            "document_id,document_name,l1,l2\nd,D,a,b\n"
        )
        tmp.close()
        path = Path(tmp.name)
        self.addCleanup(path.unlink)
        with self.assertRaises(ValueError) as ctx:
            read_backup_metadata(path)
        self.assertIn("versión inválida", str(ctx.exception))

    def test_recreate_index_bakes_settings_without_mutating_config(self):
        client = FakeClient()
        config = {"settings": {"index": {"number_of_shards": 1}}, "mappings": {}}
        recreate_index(client, index="default", config=config)
        (kind_delete, kwargs_delete), (kind_create, kwargs_create) = (
            client.indices.calls
        )
        self.assertEqual((kind_delete, kind_create), ("delete", "create"))
        self.assertTrue(kwargs_delete["ignore_unavailable"])
        index_settings = kwargs_create["body"]["settings"]["index"]
        self.assertEqual(index_settings["refresh_interval"], "-1")
        self.assertEqual(index_settings["number_of_replicas"], 0)
        self.assertEqual(index_settings["number_of_shards"], 1)
        # La configuración original no se muta: el siguiente create la recibe limpia
        self.assertNotIn("refresh_interval", config["settings"]["index"])

    def test_finalize_index_clears_load_settings_and_refreshes(self):
        # El bug que esto evita: refresh_interval -1 de por vida deja el corpus
        # indexado pero invisible para la búsqueda
        client = FakeClient()
        helpers.finalize_index(client, index="default")
        (kind_settings, kwargs_settings), (kind_refresh, _) = client.indices.calls
        self.assertEqual((kind_settings, kind_refresh), ("put_settings", "refresh"))
        self.assertEqual(kwargs_settings["index"], "default")
        for key in helpers.RESTORE_INDEX_SETTINGS:
            self.assertIsNone(kwargs_settings["body"]["index"][key])

    @override_settings(BASE_DIR="/tmp", MEDIA_ROOT="/esquite-media-test/")
    def test_pdf_uploader_refuses_traversal_names(self):
        import io
        import shutil

        from django.core.files.uploadedfile import SimpleUploadedFile

        media = Path("/tmp/esquite-media-test")
        shutil.rmtree(media, ignore_errors=True)
        media.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        good = helpers.pdf_uploader(
            SimpleUploadedFile("mi doc.pdf", b"%PDF-1.4"), "mi doc.pdf"
        )
        self.assertTrue(good)
        self.assertTrue((media / "mi doc.pdf").exists())
        self.addCleanup((media / "mi doc.pdf").unlink)
        self.assertFalse(helpers.pdf_uploader(io.BytesIO(b"x"), ".."))
        # El nombre se sanea con basename: se conserva el archivo pero dentro
        # de MEDIA_ROOT, nunca fuera
        self.assertTrue(
            helpers.pdf_uploader(SimpleUploadedFile("v.pdf", b"%PDF"), "../veneno.pdf")
        )
        self.assertTrue((media / "veneno.pdf").exists())
        self.addCleanup((media / "veneno.pdf").unlink)

    def test_csv_uploader_counts_records_not_physical_fragments(self):
        # Bug 2.1: un campo multilínea era dividido y contaba doble
        tmp = tempfile.NamedTemporaryFile(
            "w", suffix=".csv", delete=False, encoding="utf-8", newline=""
        )
        tmp.write('l1,l2,variant\n"line A\nline B",otomi,nci\nsegundo,otro,nci\n')
        tmp.close()
        record = {}
        with mock.patch.object(helpers, "bulk", fake_bulk(record)):
            rows = helpers.csv_uploader(tmp.name, "Doc", "x.pdf", doc_id="d1")
        self.assertEqual(rows, 2)
        actions = record["actions"]
        self.assertEqual(actions[0]["l1"], "line A\nline B")
        self.assertFalse(Path(tmp.name).exists())  # el temporal se borra igual


class RestoreFormTests(SimpleTestCase):
    def test_restore_url_is_registered(self):
        self.assertEqual(reverse("restore-docs"), "/corpus-admin/restore/")

    def test_csv_is_required_and_pdfs_allow_many(self):
        self.assertTrue(RestoreDocumentForm().fields["csv"].required)
        self.assertFalse(RestoreDocumentForm().fields["pdfs"].required)
        html = RestoreDocumentForm()["pdfs"].as_widget()
        self.assertIn('name="pdfs"', html)
        self.assertIn("multiple", html)
        self.assertIn('accept=".pdf"', html)


@override_settings(ALLOWED_HOSTS=["*"], ROOT_URLCONF="esquite.urls")
class RestoreViewTests(SimpleTestCase):
    """Flujo de la vista con Elasticsearch simulado: la prueba real de orden
    es que nada se borra cuando el respaldo se rechaza"""

    def setUp(self):
        self.client = Client()
        hits = [
            hit("id1", document_id="d1", document_name="D", l1="a", l2="b"),
            hit("id2", document_id="d2", document_name="D2", l1="c", l2="d"),
        ]
        path, text = export_to_file(FakeElasticsearch(hits))
        self.addCleanup(path.unlink)
        self.backup_bytes = text.encode("utf-8")

    def post_restore(self, csv_bytes=None, csv_name="bkp.csv", pdfs=(), pdf_names=()):
        csv_bytes = self.backup_bytes if csv_bytes is None else csv_bytes
        # dict con valores mixtos: archivo o lista de archivos por campo
        files: dict = {"csv": SimpleUploadedFile(csv_name, csv_bytes)}
        if pdfs:
            # lista = varios archivos bajo el mismo campo, como un input
            # multiple real
            files["pdfs"] = [SimpleUploadedFile(name, b"%PDF-1.4") for name in pdfs]
        recorder = {"calls": []}

        def record(name):
            def call(*args, **kwargs):
                recorder["calls"].append(name)

            return call

        # read_backup_metadata se queda real: es la prueba de que un respaldo
        # malo se rechaza antes de tocar Elasticsearch
        with (
            mock.patch.object(views, "get_corpus_info", lambda request: (0, [])),
            mock.patch.object(views, "pdf_uploader", record("pdf")),
            mock.patch.object(views, "recreate_index", record("recreate")),
            mock.patch.object(views, "finalize_index", record("finalize")),
            mock.patch.object(
                views, "restore_from_csv", lambda path: (2, 2, [], set(pdf_names))
            ),
        ):
            response = self.client.post(reverse("restore-docs"), files)
        # Los stubs de Django resuelven mal la sobrecarga de client.post
        return cast(HttpResponse, response), recorder

    def messages_of(self, response):
        return [m.message for m in get_messages(response.wsgi_request)]

    def test_get_renders_the_form(self):
        with mock.patch.object(views, "get_corpus_info", lambda request: (0, [])):
            response = cast(HttpResponse, self.client.get(reverse("restore-docs")))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Restaurar respaldo")
        # las dos zonas separadas que el plan pide (un CSV, PDFs varios) y la
        # ayuda de formato
        self.assertContains(response, 'id="csv-drop"')
        self.assertContains(response, 'id="pdf-drop"')
        self.assertContains(response, 'id="csv-format"')

    def test_list_docs_links_to_restore(self):
        with (
            mock.patch.object(views, "get_corpus_info", lambda request: (0, [])),
            mock.patch.object(views, "get_variants", lambda: {"status": "OK"}),
        ):
            response = self.client.get(reverse("list-docs"))
        self.assertContains(response, 'href="/corpus-admin/restore/"')
        self.assertContains(response, "Restaurar respaldo")

    def test_nonempty_index_shows_replace_warning(self):
        with mock.patch.object(views, "get_corpus_info", lambda request: (42, [])):
            response = self.client.get(reverse("restore-docs"))
        self.assertContains(response, "reemplaza el índice completo")
        self.assertContains(response, "42")

    def test_valid_backup_recreates_then_restores_and_redirects(self):
        response, recorder = self.post_restore(pdfs=("a.pdf", "b.pdf"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("list-docs"))
        # los dos PDF viajan por getlist, no solo el del cleaned_data
        self.assertEqual(recorder["calls"], ["pdf", "pdf", "recreate", "finalize"])
        text = " ".join(self.messages_of(response))
        self.assertIn("Respaldo restaurado", text)

    def test_truncated_backup_is_rejected_before_touching_elasticsearch(self):
        truncated = self.backup_bytes.split(b"#esquite-end:")[0]
        response, recorder = self.post_restore(csv_bytes=truncated)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(recorder["calls"], [])  # ni pdf ni recreate
        self.assertIn("truncado", " ".join(self.messages_of(response)))

    def test_non_csv_extension_is_rejected(self):
        response, recorder = self.post_restore(csv_name="bkp.txt")
        self.assertEqual(recorder["calls"], [])
        self.assertIn(".csv", " ".join(self.messages_of(response)))

    def test_non_pdf_in_pdfs_is_rejected(self):
        response, recorder = self.post_restore(pdfs=("veneno.txt",))
        self.assertEqual(recorder["calls"], [])
        self.assertIn("veneno.txt", " ".join(self.messages_of(response)))

    @override_settings(BASE_DIR="/tmp", MEDIA_ROOT="/esquite-media-warn/")
    def test_missing_pdf_warning_lists_only_absent_names(self):
        import shutil

        media = Path("/tmp/esquite-media-warn")
        shutil.rmtree(media, ignore_errors=True)
        media.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        (media / "existe.pdf").write_bytes(b"%PDF-1.4")
        response, _ = self.post_restore(pdf_names=["existe.pdf", "falta.pdf"])
        text = " ".join(self.messages_of(response))
        self.assertIn("Faltan", text)
        self.assertIn("falta.pdf", text)
        self.assertNotIn("existe.pdf", text)


class HeaderNormalizerTests(SimpleTestCase):
    """La cabecera se normaliza y se valida antes de cualquier efecto."""

    def test_normaliza_espacios_y_mayusculas(self):
        self.assertEqual(
            header_normalizer(" l1,l2 , variant "), ["l1", "l2", "variant"]
        )

    def test_rechaza_columna_vacia_por_coma_final(self):
        with self.assertRaisesMessage(ValueError, "nombres de columna vacíos"):
            header_normalizer("l1,l2,")

    def test_rechaza_columna_vacia_en_linea_malformada(self):
        with self.assertRaisesMessage(ValueError, "nombres de columna vacíos"):
            header_normalizer("l1,,l2")

    def test_rechaza_duplicados_despues_de_normalizar(self):
        with self.assertRaisesMessage(ValueError, "columnas duplicadas"):
            header_normalizer("l1, l2 , L1")

    def test_rechaza_faltante_de_l1(self):
        with self.assertRaisesMessage(ValueError, "'l1' y 'l2'"):
            header_normalizer("l2,variant")

    def test_rechaza_faltante_de_l2(self):
        with self.assertRaisesMessage(ValueError, "'l1' y 'l2'"):
            header_normalizer("l1,variant")

    def test_rechaza_cabecera_vacia(self):
        with self.assertRaises(ValueError):
            header_normalizer("")
        with self.assertRaises(ValueError):
            header_normalizer("\n")


class CsvReaderTests(SimpleTestCase):
    """``csv_reader`` aplica la validación de cabecera al leer el archivo."""

    def test_devuelve_cabecera_normalizada_y_datos(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            csv_path = Path(tmp_dir, "doc.csv")
            csv_path.write_text(
                " l1,l2 , variant \nhola,hi,es\nadios,bye,es\n", encoding="utf-8"
            )
            header, data = csv_reader(csv_path)
        self.assertEqual(header, ["l1", "l2", "variant"])
        self.assertEqual(data, "hola,hi,es\nadios,bye,es")

    def test_rechaza_cabecera_con_columna_vacia(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            csv_path = Path(tmp_dir, "doc.csv")
            csv_path.write_text("l1,l2,\nhola,hi\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                csv_reader(csv_path)


class CheckExtraFieldsTests(SimpleTestCase):
    """La detección de campos extra usa nombres ya normalizados."""

    def setUp(self):
        # ``check_extra_fields`` lee elastic-config.json desde el directorio
        # actual; se fija un fixture para no depender de la config local.
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        config = {
            "mappings": {
                "properties": {
                    "document_id": {"type": "keyword"},
                    "document_name": {"type": "keyword"},
                    "pdf_file": {"type": "keyword"},
                    "l1": {"type": "text"},
                    "l2": {"type": "text"},
                    "variant": {"type": "keyword"},
                }
            }
        }
        Path(tmp_dir.name, "elastic-config.json").write_text(
            json.dumps(config), encoding="utf-8"
        )
        old_cwd = os.getcwd()
        self.addCleanup(os.chdir, old_cwd)
        os.chdir(tmp_dir.name)

    def test_detecta_campos_extra_usando_nombres_recortados(self):
        header = header_normalizer(" l1,l2 , variant , Notas ")
        self.assertEqual(check_extra_fields(header), {"notas"})

    def test_no_detecta_extra_una_columna_ya_configurada(self):
        header = header_normalizer(" l1,l2 , variant ")
        self.assertEqual(check_extra_fields(header), set())


class PdfUploaderTests(SimpleTestCase):
    """``pdf_uploader`` no debe sobrescribir un PDF existente con el mismo
    nombre, salvo que el llamador pida ``overwrite``"""

    def setUp(self):
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        self.media = Path(tmp_dir.name, "media")
        self.media.mkdir()
        self.override = override_settings(BASE_DIR=tmp_dir.name, MEDIA_ROOT="/media/")
        self.override.enable()
        self.addCleanup(self.override.disable)

    def test_nombre_repetido_se_guarda_con_sufijo_sin_sobrescribir(self):
        primero = pdf_uploader(SimpleUploadedFile("x.pdf", b"uno"), "x.pdf")
        segundo = pdf_uploader(SimpleUploadedFile("x.pdf", b"dos"), "x.pdf")
        self.assertEqual(primero, "x.pdf")
        self.assertEqual(segundo, "x_1.pdf")
        self.assertEqual((self.media / "x.pdf").read_bytes(), b"uno")
        self.assertEqual((self.media / "x_1.pdf").read_bytes(), b"dos")

    def test_overwrite_reemplaza_sin_sufijo(self):
        # La restauración necesita este modo: el respaldo referencia el PDF por
        # su nombre exacto y un sufijo dejaría el enlace huérfano
        primero = pdf_uploader(SimpleUploadedFile("x.pdf", b"uno"), "x.pdf")
        segundo = pdf_uploader(
            SimpleUploadedFile("x.pdf", b"dos"), "x.pdf", overwrite=True
        )
        self.assertEqual(primero, segundo)
        self.assertEqual(segundo, "x.pdf")
        self.assertEqual((self.media / "x.pdf").read_bytes(), b"dos")
        self.assertFalse((self.media / "x_1.pdf").exists())


if __name__ == "__main__":
    unittest.main()
