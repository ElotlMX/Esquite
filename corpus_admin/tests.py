import hashlib
import tempfile
import unittest
from pathlib import Path

from corpus_admin.helpers import (
    backup_end_line,
    backup_export_lines,
    backup_metadata_line,
    parse_backup_line,
    read_backup_metadata,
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


if __name__ == "__main__":
    unittest.main()
