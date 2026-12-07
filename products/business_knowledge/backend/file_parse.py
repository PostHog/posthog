"""
File parsing for business_knowledge Stage 3.

Detects file types from content (magic bytes), not from HTTP headers or file
extensions alone. Enforces compressed + decompressed size caps. Delegates to
type-specific parsers that produce plain text suitable for the shared chunker.

Security notes:
- Compressed size is checked at the serializer layer before data reaches here.
- Magic-bytes detection prevents content-type spoofing (renaming a .exe to .pdf).
- ZIP-based formats (DOCX) are checked for decompressed size before parsing
  to guard against zip bombs. The check runs in the child process.
- Encrypted PDFs are rejected with a clear error.
- PDF, DOCX, and CSV files are parsed in a child process with CPU, memory,
  and wall-clock limits (see file_extract.py).
"""

from __future__ import annotations

import io
import os
import sys
import json
import zipfile
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import cast

import structlog

from . import file_extract
from .constants import MAX_FILE_DECOMPRESSED_BYTES, MAX_FILE_SIZE_BYTES, MAX_PARSED_FILE_TEXT_BYTES

logger = structlog.get_logger(__name__)

# Parser library exception text can quote the uploaded document, so the uploader gets a fixed
# message and the server log gets only the exception class name.
PDF_UNREADABLE_MESSAGE = "Couldn't read this PDF. Check that it opens in a PDF viewer, then upload it again."
DOCX_UNREADABLE_MESSAGE = "Couldn't read this DOCX file. Check that it opens in Word, then upload it again."
ZIP_CORRUPT_MESSAGE = "File appears corrupt — cannot read ZIP contents."
CSV_UNPARSEABLE_MESSAGE = "Couldn't parse this CSV. Check that it's a valid CSV file, then upload it again."


class FileParseError(Exception):
    """User-safe error from file parsing."""


class UnsupportedFileTypeError(FileParseError):
    pass


class EncryptedPDFError(FileParseError):
    pass


class ZipBombError(FileParseError):
    pass


class FileTooLargeError(FileParseError):
    pass


DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

ALLOWED_TYPES: dict[str, str] = {
    "application/pdf": "PDF",
    DOCX_CONTENT_TYPE: "DOCX",
    "text/markdown": "Markdown",
    "text/plain": "Plain text",
    "text/csv": "CSV",
}

MAX_CSV_ROWS = file_extract.MAX_CSV_ROWS


@dataclass(frozen=True)
class ParsedFile:
    title: str
    content: str
    content_type: str
    metadata: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def detect_content_type(data: bytes, filename: str) -> str:
    """
    Detect content type from magic bytes first, then fall back to extension
    for text-based formats that lack distinctive magic bytes.
    """
    if data[:5] == b"%PDF-":
        return "application/pdf"

    # Only the end-of-archive record is read here. The archive's entries are opened in the child process,
    # which confirms that the container is a DOCX file, because that work has no bound in this process.
    try:
        is_zip = data[:2] == b"PK" and zipfile.is_zipfile(io.BytesIO(data))
    except ValueError:
        # zipfile seeks to a negative offset when the end-of-archive record gives a false directory size.
        raise FileParseError(ZIP_CORRUPT_MESSAGE) from None
    if is_zip:
        return DOCX_CONTENT_TYPE

    lower = os.path.basename(filename).lower()
    if lower.endswith((".md", ".markdown")):
        return "text/markdown"
    if lower.endswith(".csv"):
        return "text/csv"
    if lower.endswith(".txt"):
        return "text/plain"

    # Last resort: if it decodes as UTF-8, treat as plain text.
    sample = data[:8192]
    try:
        sample.decode("utf-8")
        return "text/plain"
    except UnicodeDecodeError as exc:
        # Slicing may split a multibyte char at the boundary; if the only
        # error is "unexpected end of data" at the tail AND more data exists,
        # the full file is valid UTF-8.
        if exc.reason == "unexpected end of data" and len(data) > len(sample):
            return "text/plain"

    raise UnsupportedFileTypeError("Unsupported file type. Allowed: PDF, DOCX, Markdown (.md), CSV, plain text (.txt).")


# ---------------------------------------------------------------------------
# Filenames
# ---------------------------------------------------------------------------


def sanitize_filename(filename: str) -> str:
    """Strip path components, null bytes; cap length."""
    name = filename.replace("\\", "/")
    name = os.path.basename(name)
    name = name.replace("\x00", "")
    return name[:255] if name else "unnamed"


def _title_from_filename(filename: str) -> str:
    return filename.rsplit(".", 1)[0] if "." in filename else filename


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


PARSE_TIMEOUT_SECONDS = 30.0


def _too_complex_message(label: str) -> str:
    return f"This {label} is too complex to process. Split it into smaller files or export it again, then re-upload."


def _text_over_cap_message(label: str) -> str:
    return (
        f"This {label}'s text is over the {MAX_PARSED_FILE_TEXT_BYTES // (1024 * 1024)} MB cap. "
        "Split it into smaller files."
    )


def _run_extract(kind: str, label: str, data: bytes, *limits: int) -> file_extract.ExtractResult:
    try:
        process = subprocess.run(
            [sys.executable, "-I", file_extract.__file__, kind, str(MAX_PARSED_FILE_TEXT_BYTES), *map(str, limits)],
            input=data,
            # Drops an allocator preload that can exhaust the child's RLIMIT_AS. It is not a credential boundary.
            env={},
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=PARSE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        logger.warning("file_extract_timeout", kind=kind, timeout_seconds=PARSE_TIMEOUT_SECONDS)
        raise FileTooLargeError(_too_complex_message(label))

    if process.returncode != 0:
        logger.warning("file_extract_failed", kind=kind, returncode=process.returncode)
        raise FileTooLargeError(_too_complex_message(label))

    # The child writes one JSON line, then the extracted text as raw UTF-8. Decoding the text from a view
    # keeps a second copy of the whole document out of this process.
    header_end = process.stdout.index(b"\n")
    result = cast(file_extract.ExtractResult, json.loads(process.stdout[:header_end]))
    result["content"] = str(memoryview(process.stdout)[header_end + 1 :], "utf-8")
    error = result.get("error")
    if error == file_extract.ERROR_LIMIT_REACHED:
        raise FileTooLargeError(_too_complex_message(label))
    if error == file_extract.ERROR_TEXT_TOO_LARGE:
        raise FileTooLargeError(_text_over_cap_message(label))
    return result


def _parse_pdf(data: bytes, filename: str) -> ParsedFile:
    result = _run_extract(file_extract.KIND_PDF, "PDF", data)

    error = result.get("error")
    if error == file_extract.ERROR_ENCRYPTED:
        raise EncryptedPDFError("Encrypted PDFs are not supported. Remove the password and re-upload.")
    if error == file_extract.ERROR_TOO_MANY_PAGES:
        raise FileTooLargeError(
            f"PDF has {result['page_count']:,} pages (cap is {file_extract.MAX_PDF_PAGES:,}). Split it into smaller files."
        )
    if error is not None:
        logger.info("pdf_extract_unreadable", detail=result.get("detail", ""))
        raise FileParseError(PDF_UNREADABLE_MESSAGE)

    page_count = result["page_count"]
    if result["skipped_pages"]:
        logger.warning("pdf_page_extract_error", pages=result["skipped_pages"])

    content = result["content"]
    if not content or content.isspace():
        raise FileParseError("PDF contains no extractable text (it may be scanned/image-only).")

    return ParsedFile(
        title=_title_from_filename(filename),
        content=content,
        content_type="application/pdf",
        metadata={"source_type": "file", "file_type": "pdf", "page_count": page_count},
    )


def _parse_docx(data: bytes, filename: str) -> ParsedFile:
    result = _run_extract(file_extract.KIND_DOCX, "DOCX file", data, MAX_FILE_DECOMPRESSED_BYTES)
    error = result.get("error")
    if error == file_extract.ERROR_ZIP_TOO_LARGE:
        raise ZipBombError(f"Decompressed size exceeds the {MAX_FILE_DECOMPRESSED_BYTES // (1024 * 1024)} MB cap.")
    if error == file_extract.ERROR_ZIP_CORRUPT:
        raise FileParseError(ZIP_CORRUPT_MESSAGE)
    if error == file_extract.ERROR_ZIP_UNSUPPORTED:
        raise FileParseError("File is encrypted or uses an unsupported compression method.")
    if error == file_extract.ERROR_NOT_DOCX:
        raise UnsupportedFileTypeError(
            "Unsupported file type. Allowed: PDF, DOCX, Markdown (.md), CSV, plain text (.txt)."
        )
    if error is not None:
        logger.warning("docx_extract_unreadable", detail=result.get("detail", ""))
        raise FileParseError(DOCX_UNREADABLE_MESSAGE)

    content = result["content"]
    if not content or content.isspace():
        raise FileParseError("DOCX contains no extractable text.")

    return ParsedFile(
        title=_title_from_filename(filename),
        content=content,
        content_type=DOCX_CONTENT_TYPE,
        metadata={"source_type": "file", "file_type": "docx"},
    )


def _parse_markdown(data: bytes, filename: str) -> ParsedFile:
    text = data.decode("utf-8", errors="replace")
    if not text.strip():
        raise FileParseError("Markdown file is empty.")

    return ParsedFile(
        title=_title_from_filename(filename),
        content=text,
        content_type="text/markdown",
        metadata={"source_type": "file", "file_type": "markdown"},
    )


def _parse_txt(data: bytes, filename: str) -> ParsedFile:
    text = data.decode("utf-8", errors="replace")
    if not text.strip():
        raise FileParseError("Text file is empty.")

    return ParsedFile(
        title=_title_from_filename(filename),
        content=text,
        content_type="text/plain",
        metadata={"source_type": "file", "file_type": "txt"},
    )


def _parse_csv(data: bytes, filename: str) -> ParsedFile:
    if not data or data.isspace():
        raise FileParseError("CSV file is empty.")

    result = _run_extract(file_extract.KIND_CSV, "CSV", data)
    error = result.get("error")
    if error == file_extract.ERROR_NO_HEADER:
        raise FileParseError("CSV has no header row.")
    if error is not None:
        logger.warning("csv_parse_error", detail=result.get("detail", ""))
        raise FileParseError(CSV_UNPARSEABLE_MESSAGE)

    content = result["content"]
    if not content or content.isspace():
        raise FileParseError("CSV contains no data rows.")

    return ParsedFile(
        title=_title_from_filename(filename),
        content=content,
        content_type="text/csv",
        metadata={"source_type": "file", "file_type": "csv", "row_count": result["row_count"]},
    )


_PARSERS: dict[str, Callable[[bytes, str], ParsedFile]] = {
    "application/pdf": _parse_pdf,
    DOCX_CONTENT_TYPE: _parse_docx,
    "text/markdown": _parse_markdown,
    "text/plain": _parse_txt,
    "text/csv": _parse_csv,
}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_file(data: bytes, filename: str) -> ParsedFile:
    """
    Detect file type and parse. Entry point for Stage 3 file ingestion.

    The caller (serializer) must enforce the compressed size cap before
    calling this function. This function enforces:
    - Content-type detection from magic bytes
    - Allowlist check
    - Decompressed size cap for ZIP-based formats
    - Type-specific parse errors (encrypted PDF, empty content)
    """
    if len(data) > MAX_FILE_SIZE_BYTES:
        raise FileTooLargeError(f"File exceeds the {MAX_FILE_SIZE_BYTES // (1024 * 1024)} MB cap.")

    filename = sanitize_filename(filename)
    content_type = detect_content_type(data, filename)
    if content_type not in ALLOWED_TYPES:
        raise UnsupportedFileTypeError(f"Unsupported file type. Allowed: {', '.join(ALLOWED_TYPES.values())}.")

    parser = _PARSERS[content_type]
    return parser(data, filename)
