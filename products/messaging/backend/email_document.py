import os
import json
import time
import select
import threading
import subprocess
from pathlib import Path
from typing import IO, Any

from django.conf import settings

from products.messaging.backend.facade.contracts import (
    EmailDocumentRenderError,
    InvalidEmailDocument,
    RenderedEmailDocument,
)
from products.messaging.backend.services.design_operations import EMAIL_DOCUMENT_DESIGN_KEY

# The email editor's own renderer, bundled by `pnpm --filter=@posthog/email-document build`. Running the same code the
# editor runs keeps a server-rendered email identical to what the editor shows and saves.
RENDERER_PATH = Path(settings.BASE_DIR) / "products/workflows/packages/email-document/dist/render-email-document.js"
RENDERER_COMMAND = ["node", "--max-old-space-size=512", str(RENDERER_PATH)]
RENDER_TIMEOUT_SECONDS = 15
# Real emails are a few kilobytes of document, nested a handful of levels. The renderer's work grows faster than the
# document, and a deep tree breaks Python's own copies of it, so anything far past a real email is refused up front.
MAX_DOCUMENT_BYTES = 100_000
MAX_DOCUMENT_DEPTH = 64
MAX_DOCUMENT_NODES = 20_000
_END = object()
# A page style repeats into every block, so a small document can render far larger than itself.
MAX_RENDERED_BYTES = 5_000_000
MAX_PAGE_STYLE_LENGTH = 500


def document_size_problem(value: Any, *, check_size: bool = True) -> str | None:
    """Why a document, or a node or patch for one, is too big or too deep to take, or None when it isn't."""
    # One iterator per level, so the walk holds as much as the document is deep, not as wide.
    stack = [iter([value])]
    nodes = 0
    size = 0
    while stack:
        node = next(stack[-1], _END)
        if node is _END:
            stack.pop()
            continue
        if not isinstance(node, dict | list):
            size += len(node) if isinstance(node, str) else 8
            if check_size and size > MAX_DOCUMENT_BYTES:
                return f"The email document is larger than {MAX_DOCUMENT_BYTES // 1000} KB."
            continue
        if isinstance(node, dict):
            size += sum(len(str(key)) for key in node)
        nodes += 1
        if nodes > MAX_DOCUMENT_NODES:
            return f"The email document has more than {MAX_DOCUMENT_NODES} parts."
        if len(stack) >= MAX_DOCUMENT_DEPTH:
            return f"The email document is nested more than {MAX_DOCUMENT_DEPTH} levels deep."
        stack.append(iter(node.values() if isinstance(node, dict) else node))
    if check_size and len(json.dumps(value)) > MAX_DOCUMENT_BYTES:
        return f"The email document is larger than {MAX_DOCUMENT_BYTES // 1000} KB."
    return None


def _page_style_problem(doc: dict[str, Any]) -> str | None:
    attrs = doc.get("attrs")
    page = attrs.get("page") if isinstance(attrs, dict) else None
    for key, value in (page or {}).items() if isinstance(page, dict) else ():
        if isinstance(value, str) and len(value) > MAX_PAGE_STYLE_LENGTH:
            return f"The page style {key} is longer than {MAX_PAGE_STYLE_LENGTH} characters."
    return None


def document_of(design: Any) -> dict[str, Any] | None:
    """The editor document inside a design, if it has one. The marker that keeps a person's own plain text across an
    old-editor edit holds only attrs, and is not a document."""
    document = design.get(EMAIL_DOCUMENT_DESIGN_KEY) if isinstance(design, dict) else None
    doc = document.get("doc") if isinstance(document, dict) else None
    return doc if isinstance(doc, dict) and ("type" in doc or "content" in doc) else None


def render_email_document(doc: dict[str, Any]) -> RenderedEmailDocument:
    """Raises InvalidEmailDocument when the editor couldn't open the document, or EmailDocumentRenderError when the
    renderer itself failed, which is a fault of the deployment rather than of the document."""
    problem = document_size_problem(doc) or _page_style_problem(doc)
    if problem:
        raise InvalidEmailDocument([problem])
    payload = json.dumps({"doc": doc, "siteUrl": settings.SITE_URL}).encode()
    stdout = _run_renderer(payload)
    try:
        output = json.loads(stdout)
    except ValueError as e:
        raise EmailDocumentRenderError(f"The email renderer printed something other than JSON: {e}") from e
    if not isinstance(output, dict):
        raise EmailDocumentRenderError("The email renderer printed something other than an object.")
    if output.get("problems"):
        raise InvalidEmailDocument([str(problem) for problem in output["problems"]])
    if not output.get("design") or not output.get("html"):
        raise InvalidEmailDocument(["The document has no content to send."])
    return RenderedEmailDocument(html=output["html"], text=output.get("text") or "", design=output["design"])


def _run_renderer(payload: bytes) -> bytes:
    """The renderer's output, read in chunks so an email rendering past the size cap is stopped rather than held in
    memory. Its stderr can echo the document, so errors name only the exit code."""
    try:
        process = subprocess.Popen(
            RENDERER_COMMAND,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            # The renderer reads only stdin, so it gets none of the app's settings or credentials.
            env={"PATH": os.environ.get("PATH", "")},
        )
    except OSError as e:
        raise EmailDocumentRenderError(f"The email renderer didn't run: {e}") from e
    assert process.stdin is not None and process.stdout is not None
    deadline = time.monotonic() + RENDER_TIMEOUT_SECONDS
    chunks: list[bytes] = []
    size = 0
    try:
        # Written from a thread so a renderer that stops reading can't hold the worker past the deadline.
        threading.Thread(target=_write_and_close, args=(process.stdin, payload), daemon=True).start()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise EmailDocumentRenderError("The email renderer didn't finish in time.")
            ready, _, _ = select.select([process.stdout], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_RENDERED_BYTES:
                raise InvalidEmailDocument([f"The email renders larger than {MAX_RENDERED_BYTES // 1_000_000} MB."])
            chunks.append(chunk)
        returncode = process.wait(timeout=max(deadline - time.monotonic(), 0.1))
    except subprocess.TimeoutExpired as e:
        raise EmailDocumentRenderError("The email renderer didn't finish in time.") from e
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
    if returncode != 0:
        raise EmailDocumentRenderError(f"The email renderer exited with code {returncode}.")
    return b"".join(chunks)


def _write_and_close(stream: IO[bytes], payload: bytes) -> None:
    try:
        stream.write(payload)
        stream.close()
    except (BrokenPipeError, ValueError, OSError):
        pass
