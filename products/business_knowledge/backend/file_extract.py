"""
Text extraction for uploaded files that runs in a child process.

pypdf, python-docx and the csv module can spend unbounded CPU time and memory
on some files, and the web process cannot stop a parser call that it started
in its own thread. file_parse runs this file as a script with a wall-clock
timeout, and the script limits its own run time, CPU time and address space
before it reads the file. The web process buffers everything the script writes, so the
script also caps the size of its output and writes nothing to stderr.

The limits bound what a parse can cost. They do not isolate the parser from
the web process, because the child runs as the same operating-system user.

This module must not import Django or other parts of PostHog, because the
child starts with ``python -I`` and only needs the parser libraries.
"""

from __future__ import annotations

import io
import csv
import sys
import json
import ctypes
import signal
import logging
import zipfile
import resource
from collections.abc import Callable, Iterator
from typing import TypedDict

from docx import Document
from docx.document import Document as DocxDocument
from docx.table import Table as DocxTable
from pypdf import PdfReader
from pypdf.errors import LimitReachedError

MAX_PDF_PAGES = 2_000
MAX_CSV_ROWS = 10_000
CPU_LIMIT_SECONDS = 30
MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024
_PR_SET_DUMPABLE = 4

KIND_PDF = "pdf"
KIND_DOCX = "docx"
KIND_CSV = "csv"

ERROR_ENCRYPTED = "encrypted"
ERROR_TOO_MANY_PAGES = "too_many_pages"
ERROR_UNREADABLE = "unreadable"
ERROR_LIMIT_REACHED = "limit_reached"
ERROR_TEXT_TOO_LARGE = "text_too_large"
ERROR_NO_HEADER = "no_header"
ERROR_ZIP_CORRUPT = "zip_corrupt"
ERROR_ZIP_UNSUPPORTED = "zip_unsupported"
ERROR_ZIP_TOO_LARGE = "zip_too_large"
ERROR_NOT_DOCX = "not_docx"


class ExtractResult(TypedDict, total=False):
    error: str
    # The exception class name only. The exception message can quote the uploaded document.
    detail: str
    page_count: int
    skipped_pages: list[int]
    content: str
    row_count: int


def extract_pdf_pages(data: bytes, max_text_bytes: int) -> ExtractResult:
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            return {"error": ERROR_ENCRYPTED}
        page_count = len(reader.pages)
    except (LimitReachedError, MemoryError):
        return {"error": ERROR_LIMIT_REACHED}
    except Exception as exc:
        return {"error": ERROR_UNREADABLE, "detail": type(exc).__name__}

    if page_count > MAX_PDF_PAGES:
        return {"error": ERROR_TOO_MANY_PAGES, "page_count": page_count}

    pages: list[str] = []
    skipped_pages: list[int] = []
    text_bytes = 0
    for i, page in enumerate(reader.pages):
        try:
            text = page.extract_text() or ""
        except (LimitReachedError, MemoryError):
            # Pages can share one stream, so a skipped page would cost the same work again on the next page.
            return {"error": ERROR_LIMIT_REACHED}
        except Exception:
            text = ""
            skipped_pages.append(i)
        # pypdf can return lone surrogates, which the strict UTF-8 encoders after this module reject.
        encoded = text.encode("utf-8", "replace")
        text_bytes += len(encoded)
        if text_bytes > max_text_bytes:
            return {"error": ERROR_TEXT_TOO_LARGE}
        stripped = encoded.decode("utf-8").strip()
        if stripped:
            pages.append(f"[Page {i + 1}]\n{stripped}")
    return {"page_count": page_count, "content": "\n\n".join(pages), "skipped_pages": skipped_pages}


def _docx_heading_level(style_name: str) -> int:
    for ch in style_name:
        if ch.isdigit():
            return int(ch)
    return 1


def _docx_parts(doc: DocxDocument) -> Iterator[str]:
    for block in doc.iter_inner_content():
        if isinstance(block, DocxTable):
            for row in block.rows:
                cells = [cell.text.strip() for cell in row.cells]
                if any(cells):
                    yield " | ".join(cells)
            continue
        text = block.text.strip()
        if not text:
            continue
        style_name = (block.style.name or "").lower() if block.style else ""
        if "heading" in style_name:
            yield f"{'#' * _docx_heading_level(style_name)} {text}"
        else:
            yield text


def _zip_error(data: bytes, max_decompressed_bytes: int) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            total = 0
            for info in zf.infolist():
                with zf.open(info) as f:
                    while chunk := f.read(65536):
                        total += len(chunk)
                        if total > max_decompressed_bytes:
                            return ERROR_ZIP_TOO_LARGE
            try:
                with zf.open("[Content_Types].xml") as content_types:
                    is_docx = b"wordprocessingml" in content_types.read(4096)
            except KeyError:
                is_docx = False
    except (zipfile.BadZipFile, OSError, ValueError):
        return ERROR_ZIP_CORRUPT
    except (RuntimeError, NotImplementedError):
        # zipfile raises these for an encrypted entry and for a compression method it does not have.
        return ERROR_ZIP_UNSUPPORTED
    return None if is_docx else ERROR_NOT_DOCX


def extract_docx_text(data: bytes, max_text_bytes: int, max_decompressed_bytes: int) -> ExtractResult:
    zip_error = _zip_error(data, max_decompressed_bytes)
    if zip_error is not None:
        return {"error": zip_error}

    parts: list[str] = []
    text_bytes = 0
    try:
        for part in _docx_parts(Document(io.BytesIO(data))):
            text_bytes += len(part.encode("utf-8", "replace"))
            if text_bytes > max_text_bytes:
                return {"error": ERROR_TEXT_TOO_LARGE}
            parts.append(part)
    except MemoryError:
        return {"error": ERROR_LIMIT_REACHED}
    except Exception as exc:
        return {"error": ERROR_UNREADABLE, "detail": type(exc).__name__}

    return {"content": "\n\n".join(parts)}


def extract_csv_text(data: bytes, max_text_bytes: int) -> ExtractResult:
    try:
        reader = csv.DictReader(io.StringIO(data.decode("utf-8", errors="replace")))
        if reader.fieldnames is None:
            return {"error": ERROR_NO_HEADER}

        rows: list[str] = []
        data_row_count = 0
        rendered_bytes = 0
        for i, row in enumerate(reader):
            if i >= MAX_CSV_ROWS:
                rows.append(f"[Truncated at {MAX_CSV_ROWS:,} rows]")
                break
            line_parts = [f"{k}: {v}" for k, v in row.items() if v]
            if line_parts:
                rendered = "\n".join(line_parts)
                # Every row repeats the column names, so the rendered text can be far larger than the file.
                rendered_bytes += len(rendered.encode("utf-8", errors="replace"))
                if rendered_bytes > max_text_bytes:
                    return {"error": ERROR_TEXT_TOO_LARGE}
                rows.append(rendered)
                data_row_count += 1
    except MemoryError:
        return {"error": ERROR_LIMIT_REACHED}
    except csv.Error as exc:
        return {"error": ERROR_UNREADABLE, "detail": type(exc).__name__}

    return {"content": "\n\n".join(rows), "row_count": data_row_count}


_EXTRACTORS: dict[str, Callable[..., ExtractResult]] = {
    KIND_PDF: extract_pdf_pages,
    KIND_DOCX: extract_docx_text,
    KIND_CSV: extract_csv_text,
}


def _limit_own_resources() -> None:
    # The CPU limit does not count time spent blocked, and the timeout in the web process ends with
    # that process. SIGALRM ends this one at a wall-clock deadline even when its parent is gone.
    signal.alarm(CPU_LIMIT_SECONDS)
    if sys.platform == "linux":
        # Linux ignores RLIMIT_CORE when it pipes core dumps to a handler, and a dump holds the upload.
        if ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE) failed")
    # SIGXCPU at the CPU limit writes a core dump unless the core size limit is zero.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_LIMIT_SECONDS, CPU_LIMIT_SECONDS))
    # A parser has no reason to write a file. The result goes to a pipe, which this limit does not cover.
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    try:
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    except (ValueError, OSError):
        # macOS refuses RLIMIT_AS, so only local development may parse without a memory limit.
        if sys.platform != "darwin":
            raise


def main() -> None:
    _limit_own_resources()
    logging.disable(logging.CRITICAL)
    extract = _EXTRACTORS[sys.argv[1]]
    max_text_bytes, *other_limits = (int(arg) for arg in sys.argv[2:])
    result = extract(sys.stdin.buffer.read(), max_text_bytes, *other_limits)
    # The text goes after the JSON line as raw UTF-8, so that the web process decodes it once
    # and never holds a JSON-escaped copy of the whole document.
    content = result.pop("content", "").encode("utf-8", "replace")
    if len(content) > max_text_bytes:
        result, content = {"error": ERROR_TEXT_TOO_LARGE}, b""
    sys.stdout.buffer.write(json.dumps(result).encode() + b"\n" + content)


if __name__ == "__main__":
    main()
