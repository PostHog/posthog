"""
PDF text extraction that runs in a child process.

pypdf can spend unbounded CPU time and memory on some PDFs, and the web
process cannot stop a pypdf call that it started in its own thread.
file_parse runs this file as a script with a wall-clock timeout, and the
script limits its own CPU time and address space before it reads the PDF.

This module must not import Django or other parts of PostHog, because the
child starts with ``python -I`` and only needs pypdf.
"""

from __future__ import annotations

import io
import sys
import json
import resource
from typing import TypedDict

from pypdf import PdfReader
from pypdf.errors import LimitReachedError

MAX_PDF_PAGES = 2_000
CPU_LIMIT_SECONDS = 30
MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024

ERROR_ENCRYPTED = "encrypted"
ERROR_TOO_MANY_PAGES = "too_many_pages"
ERROR_UNREADABLE = "unreadable"
ERROR_LIMIT_REACHED = "limit_reached"


class PdfExtractResult(TypedDict, total=False):
    error: str
    detail: str
    page_count: int
    pages: list[str]
    skipped_pages: list[int]


def extract_pdf_pages(data: bytes) -> PdfExtractResult:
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
    for i, page in enumerate(reader.pages):
        try:
            pages.append(page.extract_text() or "")
        except LimitReachedError:
            # pypdf raises this only when a stream inflates past its size cap. Pages can share
            # one stream, so skipping the page would inflate the same stream again for every
            # other page that uses it.
            return {"error": ERROR_LIMIT_REACHED}
        except Exception:
            pages.append("")
            skipped_pages.append(i)
    return {"page_count": page_count, "pages": pages, "skipped_pages": skipped_pages}


def _limit_own_resources() -> None:
    # The kernel stops the process with SIGXCPU at the CPU limit, and that signal writes a core dump
    # of up to MEMORY_LIMIT_BYTES unless the core size limit is zero.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_LIMIT_SECONDS, CPU_LIMIT_SECONDS))
    try:
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    except (ValueError, OSError):
        # macOS refuses RLIMIT_AS. Production runs on Linux, where the call succeeds.
        pass


def main() -> None:
    _limit_own_resources()
    data = sys.stdin.buffer.read()
    json.dump(extract_pdf_pages(data), sys.stdout)


if __name__ == "__main__":
    main()
