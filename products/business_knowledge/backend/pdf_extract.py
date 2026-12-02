"""
PDF text extraction that runs in a child process.

pypdf can spend unbounded CPU time and memory on some PDFs, and the web
process cannot stop a pypdf call that it started in its own thread.
file_parse runs this file as a script with a wall-clock timeout, and the
script limits its own CPU time and address space before it reads the PDF.
The web process buffers everything the script writes, so the script also
caps the size of its output and writes nothing to stderr.

This module must not import Django or other parts of PostHog, because the
child starts with ``python -I`` and only needs pypdf.
"""

from __future__ import annotations

import io
import sys
import json
import logging
import resource
from typing import TypedDict

from pypdf import PdfReader
from pypdf.errors import LimitReachedError

MAX_PDF_PAGES = 2_000
CPU_LIMIT_SECONDS = 30
MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024
MAX_JSON_OVERHEAD = 2

ERROR_ENCRYPTED = "encrypted"
ERROR_TOO_MANY_PAGES = "too_many_pages"
ERROR_UNREADABLE = "unreadable"
ERROR_LIMIT_REACHED = "limit_reached"
ERROR_TEXT_TOO_LARGE = "text_too_large"


class PdfExtractResult(TypedDict, total=False):
    error: str
    detail: str
    page_count: int
    pages: list[str]
    skipped_pages: list[int]


def extract_pdf_pages(data: bytes, max_text_bytes: int) -> PdfExtractResult:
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


def _limit_own_resources() -> None:
    # SIGXCPU at the CPU limit writes a core dump unless the core size limit is zero.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_LIMIT_SECONDS, CPU_LIMIT_SECONDS))
    try:
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    except (ValueError, OSError):
        # macOS refuses RLIMIT_AS, so only local development may parse without a memory limit.
        if sys.platform != "darwin":
            raise


def main() -> None:
    _limit_own_resources()
    logging.disable(logging.CRITICAL)
    max_text_bytes = int(sys.argv[1])
    result = extract_pdf_pages(sys.stdin.buffer.read(), max_text_bytes)
    payload = json.dumps(result, ensure_ascii=False).encode("utf-8", "replace")
    if len(payload) > max_text_bytes * MAX_JSON_OVERHEAD:
        payload = json.dumps({"error": ERROR_TEXT_TOO_LARGE}).encode()
    sys.stdout.buffer.write(payload)


if __name__ == "__main__":
    main()
