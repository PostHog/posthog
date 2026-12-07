import io
import os
import sys
import signal
import struct
import zipfile
import subprocess

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from pypdf import PageObject
from pypdf.errors import LimitReachedError
from rest_framework import status as http_status

from posthog.redis import get_client

from products.business_knowledge.backend import file_extract, file_parse
from products.business_knowledge.backend.constants import CHUNK_HARD_MAX_CHARS, MAX_FILE_SIZE_BYTES, MAX_TEXT_SIZE_BYTES
from products.business_knowledge.backend.file_extract import ERROR_LIMIT_REACHED, ERROR_UNREADABLE, extract_pdf_pages
from products.business_knowledge.backend.file_parse import (
    DOCX_UNREADABLE_MESSAGE,
    PDF_UNREADABLE_MESSAGE,
    EncryptedPDFError,
    FileParseError,
    FileTooLargeError,
    UnsupportedFileTypeError,
    ZipBombError,
    detect_content_type,
    parse_file,
    sanitize_filename,
)
from products.business_knowledge.backend.logic import create_file_source, file_parse_lock_key
from products.business_knowledge.backend.models import KnowledgeChunk, KnowledgeDocument, KnowledgeSource

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_minimal_pdf(pages: tuple[str | None, ...] = ("Hello from page 1",), encrypted: bool = False) -> bytes:
    from pypdf import PdfWriter
    from pypdf.generic import ContentStream, DictionaryObject, NameObject

    # pypdf has no high-level text API, so each text page gets a hand-written
    # content stream drawing one line in a standard Helvetica font. None makes
    # a blank page.
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(width=612, height=792)
        if text is None:
            continue
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        stream = ContentStream(None, writer)
        stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
        page.replace_contents(stream)

    buf = io.BytesIO()
    if encrypted:
        writer.encrypt("secret")
    writer.write(buf)
    return buf.getvalue()


def _make_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _make_minimal_docx(text: str = "Hello World") -> bytes:
    from docx import Document

    doc = Document()
    doc.add_heading("Test Heading", level=1)
    doc.add_paragraph(text)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_docx_with_table() -> bytes:
    from docx import Document

    doc = Document()
    doc.add_heading("Report", level=1)
    doc.add_paragraph("Intro paragraph.")
    table = doc.add_table(rows=3, cols=2)
    table.cell(0, 0).text = "Name"
    table.cell(0, 1).text = "Role"
    table.cell(1, 0).text = "Alice"
    table.cell(1, 1).text = "Engineer"
    table.cell(2, 0).text = "Bob"
    table.cell(2, 1).text = "Designer"
    doc.add_paragraph("Closing paragraph.")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_table_only_docx() -> bytes:
    from docx import Document

    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "A"
    table.cell(0, 1).text = "B"
    table.cell(1, 0).text = "C"
    table.cell(1, 1).text = "D"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# detect_content_type
# ---------------------------------------------------------------------------


class TestDetectContentType:
    def test_pdf_from_magic_bytes(self) -> None:
        assert detect_content_type(b"%PDF-1.4 ...", "mystery.bin") == "application/pdf"

    def test_docx_from_zip_structure(self) -> None:
        data = _make_minimal_docx()
        assert detect_content_type(data, "doc.docx") == (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )

    @parameterized.expand(
        [
            ("readme.md", "text/markdown"),
            ("README.MARKDOWN", "text/markdown"),
            ("data.csv", "text/csv"),
            ("notes.txt", "text/plain"),
        ]
    )
    def test_text_formats_from_extension(self, filename: str, expected: str) -> None:
        assert detect_content_type(b"some text content", filename) == expected

    def test_unknown_utf8_falls_back_to_plain_text(self) -> None:
        assert detect_content_type(b"just utf8", "noext") == "text/plain"

    def test_binary_garbage_rejected(self) -> None:
        with pytest.raises(UnsupportedFileTypeError):
            detect_content_type(b"\x89PNG\r\n\x1a\n", "image.png")

    def test_mimetype_spoof_pdf_extension_but_text_content(self) -> None:
        # A .pdf extension with text content should be detected as text/plain
        # from magic bytes (no %PDF- prefix), falling through to extension
        # check. Since .pdf isn't in the text extension list, it falls to
        # UTF-8 check and becomes text/plain.
        result = detect_content_type(b"This is not a PDF", "fake.pdf")
        assert result == "text/plain"

    def test_mimetype_spoof_txt_extension_but_pdf_content(self) -> None:
        pdf_data = _make_minimal_pdf()
        result = detect_content_type(pdf_data, "sneaky.txt")
        assert result == "application/pdf"

    def test_pk_prefixed_text_falls_through_to_extension(self) -> None:
        data = b"PKCS#11 is a standard for cryptographic token interfaces."
        assert detect_content_type(data, "notes.txt") == "text/plain"

    def test_pk_prefixed_text_falls_through_to_utf8(self) -> None:
        data = b"PK stands for something in this context."
        assert detect_content_type(data, "noext") == "text/plain"

    @parameterized.expand(
        [
            ("plain_zip", _make_zip({"data.txt": "Hello from a zip"}), "archive.csv"),
            (
                "xlsx",
                _make_zip(
                    {
                        "[Content_Types].xml": '<Types><Default Extension="xml" ContentType="application/xml"/></Types>',
                        "xl/workbook.xml": "<workbook/>",
                    }
                ),
                "sheet.xlsx",
            ),
        ]
    )
    def test_non_docx_zip_rejected(self, _name: str, data: bytes, filename: str) -> None:
        with pytest.raises(UnsupportedFileTypeError):
            parse_file(data, filename)

    def test_utf8_multibyte_boundary_split(self) -> None:
        prefix = b"A" * 8190
        # 3-byte UTF-8 char (e.g. U+2603 SNOWMAN: \xe2\x98\x83)
        data = prefix + "☃".encode() + b"more text"
        assert detect_content_type(data, "noext") == "text/plain"


# ---------------------------------------------------------------------------
# sanitize_filename
# ---------------------------------------------------------------------------


class TestSanitizeFilename:
    def test_strips_path_components(self) -> None:
        assert sanitize_filename("/etc/passwd") == "passwd"
        assert sanitize_filename("..\\..\\secret.txt") == "secret.txt"

    def test_removes_null_bytes(self) -> None:
        assert sanitize_filename("file\x00name.txt") == "filename.txt"

    def test_caps_length(self) -> None:
        long_name = "a" * 300 + ".pdf"
        assert len(sanitize_filename(long_name)) <= 255

    def test_empty_becomes_unnamed(self) -> None:
        assert sanitize_filename("") == "unnamed"


# ---------------------------------------------------------------------------
# parse_file — happy paths
# ---------------------------------------------------------------------------


class TestParseFileHappyPaths:
    def test_parse_txt(self) -> None:
        result = parse_file(b"Hello, world!\n\nSecond paragraph.", "notes.txt")
        assert result.content_type == "text/plain"
        assert "Hello, world!" in result.content
        assert result.title == "notes"
        assert result.metadata["file_type"] == "txt"

    def test_parse_markdown(self) -> None:
        md = b"# Heading\n\nSome text\n\n## Sub\n\nMore text"
        result = parse_file(md, "readme.md")
        assert result.content_type == "text/markdown"
        assert "# Heading" in result.content
        assert result.metadata["file_type"] == "markdown"

    def test_parse_csv(self) -> None:
        csv_data = b"name,age\nAlice,30\nBob,25"
        result = parse_file(csv_data, "people.csv")
        assert result.content_type == "text/csv"
        assert "name: Alice" in result.content
        assert "age: 30" in result.content
        assert result.metadata["row_count"] == 2

    def test_parse_pdf(self) -> None:
        data = _make_minimal_pdf(pages=("Hello from page 1", None, "Closing page"))
        result = parse_file(data, "guide.pdf")
        assert result.content_type == "application/pdf"
        assert result.title == "guide"
        assert result.content == "[Page 1]\nHello from page 1\n\n[Page 3]\nClosing page"
        assert result.metadata == {"source_type": "file", "file_type": "pdf", "page_count": 3}

    def test_parse_docx(self) -> None:
        data = _make_minimal_docx("Test paragraph")
        result = parse_file(data, "doc.docx")
        assert result.content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        assert "Test paragraph" in result.content
        assert "# Test Heading" in result.content
        assert result.metadata["file_type"] == "docx"

    def test_parse_docx_with_table(self) -> None:
        data = _make_docx_with_table()
        result = parse_file(data, "report.docx")
        assert "Alice | Engineer" in result.content
        assert "Intro paragraph" in result.content
        assert "Closing paragraph" in result.content

    def test_parse_docx_table_only(self) -> None:
        data = _make_table_only_docx()
        result = parse_file(data, "table.docx")
        assert "A" in result.content
        assert "D" in result.content

    def test_title_from_sanitized_filename(self) -> None:
        result = parse_file(b"hello", "../../evil/notes.txt")
        assert result.title == "notes"

    def test_csv_row_count_excludes_truncation_marker(self) -> None:
        header = "col1,col2\n"
        rows = "".join(f"val{i},data{i}\n" for i in range(15_000))
        data = (header + rows).encode()
        result = parse_file(data, "big.csv")
        assert result.metadata["row_count"] == 10_000


def _make_docx_with_main_part_type(main_part_content_type: str) -> bytes:
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Override PartName="/docProps/app.xml"'
        ' ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.extended+xml"/>'
        f'<Override PartName="/word/document.xml" ContentType="{main_part_content_type}"/>'
        "</Types>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1"'
        ' Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"'
        ' Target="word/document.xml"/>'
        "</Relationships>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr("word/document.xml", "<w:document/>")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# parse_file — security rejections
# ---------------------------------------------------------------------------


class TestParseFileSecurity:
    def test_oversized_file_rejected(self) -> None:
        data = b"x" * (MAX_FILE_SIZE_BYTES + 1)
        with pytest.raises(FileTooLargeError):
            parse_file(data, "huge.txt")

    def test_encrypted_pdf_rejected(self) -> None:
        data = _make_minimal_pdf(encrypted=True)
        with pytest.raises(EncryptedPDFError, match="Encrypted"):
            parse_file(data, "secret.pdf")

    @parameterized.expand(
        [
            ("pdf", _make_minimal_pdf(), "slow.pdf"),
            ("docx", _make_minimal_docx(), "slow.docx"),
            ("zip_that_is_not_docx", _make_zip({"data.txt": "Hello from a zip"}), "slow.zip"),
            ("csv", b"name,value\nfoo,1\n", "slow.csv"),
        ]
    )
    def test_parse_over_time_budget_rejected(self, _name: str, data: bytes, filename: str) -> None:
        with patch.object(file_parse, "PARSE_TIMEOUT_SECONDS", 0.001):
            with pytest.raises(FileTooLargeError, match="too complex"):
                parse_file(data, filename)

    @parameterized.expand([("decompression_cap", LimitReachedError("limit")), ("memory", MemoryError())])
    def test_pdf_page_over_resource_limit_rejects_file(self, _name: str, error: Exception) -> None:
        with patch.object(PageObject, "extract_text", side_effect=error):
            assert extract_pdf_pages(_make_minimal_pdf(), max_text_bytes=1024) == {"error": ERROR_LIMIT_REACHED}

    def test_child_ends_at_wall_clock_deadline_without_parent_timeout(self) -> None:
        script = (
            "import sys, signal; sys.path.insert(0, sys.argv[1]); import file_extract; "
            "file_extract.CPU_LIMIT_SECONDS = 1; file_extract._limit_own_resources(); signal.pause()"
        )
        process = subprocess.run(
            [sys.executable, "-I", "-c", script, os.path.dirname(file_extract.__file__)], timeout=20, check=False
        )
        assert process.returncode == -signal.SIGALRM

    @pytest.mark.skipif(sys.platform != "linux", reason="prctl is a Linux system call")
    def test_child_cannot_be_core_dumped(self) -> None:
        script = (
            "import sys, ctypes; sys.path.insert(0, sys.argv[1]); import file_extract; "
            "file_extract._limit_own_resources(); sys.exit(ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))"
        )
        process = subprocess.run(
            [sys.executable, "-I", "-c", script, os.path.dirname(file_extract.__file__)], timeout=20, check=False
        )
        assert process.returncode == 0

    def test_pdf_open_out_of_memory_rejects_file(self) -> None:
        with patch.object(file_extract, "PdfReader", side_effect=MemoryError()):
            assert extract_pdf_pages(_make_minimal_pdf(), max_text_bytes=1024) == {"error": ERROR_LIMIT_REACHED}

    def test_unreadable_pdf_reports_exception_type_only(self) -> None:
        with patch.object(file_extract, "PdfReader", side_effect=ValueError("text quoted from the document")):
            assert extract_pdf_pages(_make_minimal_pdf(), max_text_bytes=1024) == {
                "error": ERROR_UNREADABLE,
                "detail": "ValueError",
            }

    def test_pdf_lone_surrogate_replaced(self) -> None:
        with patch.object(PageObject, "extract_text", return_value="a\ud800b"):
            assert extract_pdf_pages(_make_minimal_pdf(), max_text_bytes=1024)["content"] == "[Page 1]\na?b"

    def test_pdf_text_over_cap_rejected(self) -> None:
        with patch.object(file_parse, "MAX_PARSED_FILE_TEXT_BYTES", 5):
            with pytest.raises(FileTooLargeError, match="text is over"):
                parse_file(_make_minimal_pdf(), "long.pdf")

    def test_csv_whose_rendered_text_passes_the_cap_rejected(self) -> None:
        header = ",".join(f"column_{i}" for i in range(50))
        data = "\n".join([header, *[",".join("x" * 50)] * 100]).encode()
        with patch("products.business_knowledge.backend.file_parse.MAX_PARSED_FILE_TEXT_BYTES", 2 * len(data)):
            with pytest.raises(FileTooLargeError, match="CSV"):
                parse_file(data, "wide.csv")

    def test_zip_with_false_directory_size_rejected(self) -> None:
        end_record = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 1, 1, 0xFFFFFFF0, 0, 0)
        with pytest.raises(FileParseError, match="corrupt"):
            parse_file(b"PK\x03\x04" + b"x" * 20 + end_record, "forged.docx")

    def test_zip_bomb_docx_rejected(self) -> None:
        content_types_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml"'
            ' ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>"
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("[Content_Types].xml", content_types_xml)
            zf.writestr("word/document.xml", "A" * 200)
        data = buf.getvalue()
        with patch("products.business_knowledge.backend.file_parse.MAX_FILE_DECOMPRESSED_BYTES", 50):
            with pytest.raises(ZipBombError):
                parse_file(data, "bomb.docx")

    @parameterized.expand(
        [
            (
                "malformed_pdf",
                b"%PDF-1.4 this is not a real PDF structure at all",
                "broken.pdf",
                PDF_UNREADABLE_MESSAGE,
            ),
            (
                "docx_with_non_word_main_part",
                _make_docx_with_main_part_type("application/octet-stream"),
                "odd.docx",
                DOCX_UNREADABLE_MESSAGE,
            ),
        ]
    )
    def test_unreadable_file_returns_fixed_message(self, _name, data, filename, expected_message) -> None:
        with pytest.raises(FileParseError) as excinfo:
            parse_file(data, filename)
        assert str(excinfo.value) == expected_message

    def test_unsupported_binary_rejected(self) -> None:
        with pytest.raises(UnsupportedFileTypeError):
            parse_file(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100, "image.png")

    def test_empty_txt_rejected(self) -> None:
        with pytest.raises(FileParseError, match="empty"):
            parse_file(b"   \n  ", "empty.txt")

    def test_empty_csv_rejected(self) -> None:
        with pytest.raises(FileParseError, match="empty"):
            parse_file(b"", "empty.csv")

    def test_csv_max_rows_truncated(self) -> None:
        header = "col1,col2\n"
        rows = "".join(f"val{i},data{i}\n" for i in range(15_000))
        data = (header + rows).encode()
        result = parse_file(data, "big.csv")
        assert "Truncated" in result.content


# ---------------------------------------------------------------------------
# API integration
# ---------------------------------------------------------------------------


class TestFileSourceAPIIntegration(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/business_knowledge/sources/"

    def test_upload_txt_file(self) -> None:
        content = b"Hello world\n\nSecond paragraph about pricing."
        uploaded = io.BytesIO(content)
        uploaded.name = "notes.txt"
        response = self.client.post(
            self.url,
            {"name": "My notes", "file": uploaded, "source_type": "file"},
            format="multipart",
        )
        assert response.status_code == http_status.HTTP_201_CREATED, response.content
        body = response.json()
        assert body["source_type"] == "file"
        assert body["status"] == "ready"
        assert body["original_filename"] == "notes.txt"
        assert body["file_content_type"] == "text/plain"
        assert body["chunk_count"] >= 1

        source = KnowledgeSource.objects.unscoped().get(id=body["id"])
        assert KnowledgeDocument.objects.unscoped().filter(source=source, team=self.team).count() == 1
        assert KnowledgeChunk.objects.unscoped().filter(source=source, team=self.team).count() >= 1

    def _upload_txt(self) -> int:
        uploaded = io.BytesIO(b"Hello world")
        uploaded.name = "notes.txt"
        response = self.client.post(
            self.url, {"name": "My notes", "file": uploaded, "source_type": "file"}, format="multipart"
        )
        return response.status_code

    def test_upload_rejected_while_another_file_parses_for_the_team(self) -> None:
        key = file_parse_lock_key(self.team.id)
        get_client().set(key, "another-request", ex=60)
        self.addCleanup(get_client().delete, key)
        assert self._upload_txt() == http_status.HTTP_409_CONFLICT

    def test_upload_releases_the_team_parse_lock(self) -> None:
        assert self._upload_txt() == http_status.HTTP_201_CREATED
        assert self._upload_txt() == http_status.HTTP_201_CREATED

    def test_upload_that_outlives_its_parse_lock_keeps_a_newer_lock(self) -> None:
        key = file_parse_lock_key(self.team.id)
        self.addCleanup(get_client().delete, key)

        def parse_while_a_newer_request_takes_the_lock(data: bytes, filename: str) -> file_parse.ParsedFile:
            get_client().set(key, "newer-request", ex=60)
            return parse_file(data, filename)

        with patch.object(file_parse, "parse_file", side_effect=parse_while_a_newer_request_takes_the_lock):
            assert self._upload_txt() == http_status.HTTP_201_CREATED
        assert get_client().get(key) == b"newer-request"

    def test_upload_parse_lock_expires_soon_after_the_parse_deadline(self) -> None:
        key = file_parse_lock_key(self.team.id)
        lock_seconds_during_parse: list[int] = []

        def parse_and_read_the_lock(data: bytes, filename: str) -> file_parse.ParsedFile:
            lock_seconds_during_parse.append(get_client().ttl(key))
            return parse_file(data, filename)

        with patch.object(file_parse, "parse_file", side_effect=parse_and_read_the_lock):
            assert self._upload_txt() == http_status.HTTP_201_CREATED
        assert 0 < lock_seconds_during_parse[0] <= file_parse.PARSE_TIMEOUT_SECONDS + 10

    def test_upload_csv_file(self) -> None:
        content = b"name,role\nAlice,Engineer\nBob,Designer"
        uploaded = io.BytesIO(content)
        uploaded.name = "team.csv"
        response = self.client.post(
            self.url,
            {"name": "Team roster", "file": uploaded, "source_type": "file"},
            format="multipart",
        )
        assert response.status_code == http_status.HTTP_201_CREATED
        body = response.json()
        assert body["file_content_type"] == "text/csv"
        assert body["chunk_count"] >= 1

    def test_upload_markdown_file(self) -> None:
        content = b"# FAQ\n\n## What is PostHog?\n\nPostHog is a product analytics platform."
        uploaded = io.BytesIO(content)
        uploaded.name = "faq.md"
        response = self.client.post(
            self.url,
            {"name": "FAQ", "file": uploaded, "source_type": "file"},
            format="multipart",
        )
        assert response.status_code == http_status.HTTP_201_CREATED
        body = response.json()
        assert body["file_content_type"] == "text/markdown"

    def test_upload_markdown_above_pasted_text_cap(self) -> None:
        uploaded = io.BytesIO(b"a" * (MAX_TEXT_SIZE_BYTES + 1))
        uploaded.name = "handbook.md"
        response = self.client.post(
            self.url,
            {"name": "Handbook", "file": uploaded, "source_type": "file"},
            format="multipart",
        )
        assert response.status_code == http_status.HTTP_201_CREATED, response.content

    def test_long_markdown_inserts_past_the_postgres_parameter_limit(self) -> None:
        # One unbatched INSERT binds every column of every row. Postgres rejects
        # more than 65535 parameters. No-space text is one chunk per hard max.
        source = create_file_source(
            team_id=self.team.id,
            created_by_id=self.user.id,
            name="Long handbook",
            file_data=b"a" * (CHUNK_HARD_MAX_CHARS * 7_000),
            original_filename="handbook.md",
        )
        assert KnowledgeChunk.objects.unscoped().filter(source_id=source.id).count() > 6_000

    def test_parsed_text_over_cap_names_the_real_limit(self) -> None:
        with patch("products.business_knowledge.backend.logic.MAX_PARSED_FILE_TEXT_BYTES", 100):
            uploaded = io.BytesIO(b"a" * 200)
            uploaded.name = "notes.md"
            response = self.client.post(
                self.url,
                {"name": "Notes", "file": uploaded, "source_type": "file"},
                format="multipart",
            )
        assert response.status_code == http_status.HTTP_400_BAD_REQUEST
        body = response.content.decode()
        assert "0 MB" not in body
        assert "100 bytes" in body

    def test_upload_docx_file(self) -> None:
        data = _make_minimal_docx("DOCX test content")
        uploaded = io.BytesIO(data)
        uploaded.name = "document.docx"
        response = self.client.post(
            self.url,
            {"name": "Word doc", "file": uploaded, "source_type": "file"},
            format="multipart",
        )
        assert response.status_code == http_status.HTTP_201_CREATED
        body = response.json()
        assert body["file_content_type"] == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        assert body["chunk_count"] >= 1

    def test_upload_rejects_unsupported_type(self) -> None:
        uploaded = io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
        uploaded.name = "image.png"
        response = self.client.post(
            self.url,
            {"name": "Image", "file": uploaded, "source_type": "file"},
            format="multipart",
        )
        assert response.status_code == http_status.HTTP_400_BAD_REQUEST

    def test_upload_rejects_oversized_file(self) -> None:
        # The serializer checks UploadedFile.size which Django sets from the
        # actual content length. We can't send 50 MB in a unit test, but the
        # parse_file size guard is tested separately in TestParseFileSecurity.
        # Here we verify the parse_file guard fires at the API layer by
        # monkey-patching the cap to a tiny value.
        with patch("products.business_knowledge.backend.file_parse.MAX_FILE_SIZE_BYTES", 10):
            uploaded = io.BytesIO(b"x" * 100)
            uploaded.name = "big.txt"
            response = self.client.post(
                self.url,
                {"name": "Too big", "file": uploaded, "source_type": "file"},
                format="multipart",
            )
        assert response.status_code == http_status.HTTP_400_BAD_REQUEST

    def test_upload_missing_file_field(self) -> None:
        response = self.client.post(
            self.url,
            {"name": "No file", "source_type": "file"},
            format="multipart",
        )
        assert response.status_code == http_status.HTTP_400_BAD_REQUEST

    def test_upload_missing_name(self) -> None:
        uploaded = io.BytesIO(b"content")
        uploaded.name = "data.txt"
        response = self.client.post(
            self.url,
            {"file": uploaded, "source_type": "file"},
            format="multipart",
        )
        assert response.status_code == http_status.HTTP_400_BAD_REQUEST

    def test_file_source_appears_in_list(self) -> None:
        uploaded = io.BytesIO(b"test content")
        uploaded.name = "test.txt"
        self.client.post(
            self.url,
            {"name": "Listed file", "file": uploaded, "source_type": "file"},
            format="multipart",
        )
        response = self.client.get(self.url)
        names = [r["name"] for r in response.json()["results"]]
        assert "Listed file" in names

    def test_file_source_cross_team_isolation(self) -> None:
        from posthog.models.team import Team

        uploaded = io.BytesIO(b"secret data")
        uploaded.name = "secret.txt"
        self.client.post(
            self.url,
            {"name": "Secret", "file": uploaded, "source_type": "file"},
            format="multipart",
        )
        source = KnowledgeSource.objects.unscoped().filter(team=self.team).first()
        assert source is not None

        other_team = Team.objects.create_with_data(
            organization=self.organization, initiating_user=self.user, name="Other"
        )
        other_url = f"/api/projects/{other_team.id}/business_knowledge/sources/"
        response = self.client.get(f"{other_url}{source.id}/")
        assert response.status_code == http_status.HTTP_404_NOT_FOUND
