"""
Text extraction for uploaded files that runs in a child process.

pypdf, python-docx and the csv module can spend unbounded CPU time and memory
on some files, and the web process cannot stop a parser call that it started
in its own thread. file_parse runs this file as a script with a wall-clock
timeout, and the script limits its own CPU time and address space before it
reads the file. The web process buffers everything the script writes, so the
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
import logging
import zipfile
import resource
from typing import TypedDict

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table as DocxTable
from pypdf import PdfReader
from pypdf.errors import LimitReachedError

MAX_PDF_PAGES = 2_000
MAX_CSV_ROWS = 10_000
CPU_LIMIT_SECONDS = 30
MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024
MAX_JSON_OVERHEAD = 2

KIND_PDF = "pdf"
KIND_DOCX = "docx"
KIND_CSV = "csv"

ERROR_ENCRYPTED = "encrypted"
ERROR_TOO_MANY_PAGES = "too_many_pages"
ERROR_UNREADABLE = "unreadable"
ERROR_LIMIT_REACHED = "limit_reached"
ERROR_TEXT_TOO_LARGE = "text_too_large"
ERROR_NO_HEADER = "no_header"


class ExtractResult(TypedDict, total=False):
    error: str
    detail: str
    page_count: int
    pages: list[str]
    skipped_pages: list[int]
    content: str
    row_count: int


def extract_pdf_pages(data: bytes, max_text_bytes: int) -> ExtractResult:
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            return {"error": ERROR_ENCRYPTED}
        page_count = len(reader.pages)
    except LimitReachedError:
        return {"error": ERROR_LIMIT_REACHED}
    except Exception as exc:
        return {"error": ERROR_UNREADABLE, "detail": str(exc)}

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
        pages.append(encoded.decode("utf-8"))
    return {"page_count": page_count, "pages": pages, "skipped_pages": skipped_pages}


def extract_docx_text(data: bytes, max_text_bytes: int) -> ExtractResult:
    try:
        doc = Document(io.BytesIO(data))
    except MemoryError:
        return {"error": ERROR_LIMIT_REACHED}
    except (PackageNotFoundError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        return {"error": ERROR_UNREADABLE, "detail": str(exc)}

    parts: list[str] = []
    text_bytes = 0
    try:
        for block in doc.iter_inner_content():
            if isinstance(block, DocxTable):
                for row in block.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    if not any(cells):
                        continue
                    part = " | ".join(cells)
                    text_bytes += len(part.encode("utf-8", "replace"))
                    if text_bytes > max_text_bytes:
                        return {"error": ERROR_TEXT_TOO_LARGE}
                    parts.append(part)
            else:
                text = block.text.strip()
                if not text:
                    continue
                style_name = (block.style.name or "").lower() if block.style else ""
                if "heading" in style_name:
                    level = 1
                    for ch in style_name:
                        if ch.isdigit():
                            level = int(ch)
                            break
                    part = f"{'#' * level} {text}"
                else:
                    part = text
                text_bytes += len(part.encode("utf-8", "replace"))
                if text_bytes > max_text_bytes:
                    return {"error": ERROR_TEXT_TOO_LARGE}
                parts.append(part)
    except MemoryError:
        return {"error": ERROR_LIMIT_REACHED}
    except Exception as exc:
        return {"error": ERROR_UNREADABLE, "detail": str(exc)}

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
        return {"error": ERROR_UNREADABLE, "detail": str(exc)}

    return {"content": "\n\n".join(rows), "row_count": data_row_count}


_EXTRACTORS = {KIND_PDF: extract_pdf_pages, KIND_DOCX: extract_docx_text, KIND_CSV: extract_csv_text}


def _limit_own_resources() -> None:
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
    max_text_bytes = int(sys.argv[2])
    result = extract(sys.stdin.buffer.read(), max_text_bytes)
    payload = json.dumps(result, ensure_ascii=False).encode("utf-8", "replace")
    if len(payload) > max_text_bytes * MAX_JSON_OVERHEAD:
        payload = json.dumps({"error": ERROR_TEXT_TOO_LARGE}).encode()
    sys.stdout.buffer.write(payload)


if __name__ == "__main__":
    main()
