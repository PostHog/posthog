import os
import json
import time
import select
import threading
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

from django.conf import settings

from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded, RateLimit
from posthog.utils import generate_short_id

from products.messaging.backend.facade.contracts import (
    EmailDocumentRenderBusy,
    EmailDocumentRenderError,
    InvalidEmailDocument,
    RenderedEmailDocument,
)
from products.messaging.backend.services.design_operations import EMAIL_DOCUMENT_DESIGN_KEY

# The email editor's own renderer, bundled by `pnpm --filter=@posthog/email-document build`. Running the same code the
# editor runs keeps a server-rendered email identical to what the editor shows and saves.
RENDERER_PATH = Path(settings.BASE_DIR) / "products/workflows/packages/email-document/dist/render-email-document.js"
# The permission model lets the renderer read its own bundle and nothing else: no other files, no network and no child
# processes, so a document that found a flaw in the renderer still can't reach the app's files or the network.
RENDERER_COMMAND = [
    "node",
    "--max-old-space-size=512",
    "--permission",
    f"--allow-fs-read={RENDERER_PATH.parent}/",
    str(RENDERER_PATH),
]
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

# A save renders its emails one after another, so one save holds one slot at a time, and the editor's own saves carry
# html and never render. The project cap stops one project's burst of saves from tying up the web workers, and the
# global cap bounds how many node processes the fleet runs at once.
MAX_CONCURRENT_RENDERS_PER_PROJECT = 5
MAX_CONCURRENT_RENDERS = 50
# Long enough for two renders that overlap by chance to wait for each other rather than fail.
RENDER_SLOT_WAIT_SECONDS = 2.0
RENDER_SLOT_RETRY_AFTER_SECONDS = 2


def _render_limit(name: str, max_concurrency: int, key: str) -> RateLimit:
    return RateLimit(
        max_concurrency=max_concurrency,
        limit_name=name,
        get_task_name=lambda *, team_id, task_id: key.format(team_id=team_id),
        get_task_id=lambda *, team_id, task_id: task_id,
        # A slot outlives the render's own deadline, so it frees itself only when the worker died mid-render.
        ttl=RENDER_TIMEOUT_SECONDS * 2,
        retry=0.1,
        retry_jitter=True,
        retry_timeout=RENDER_SLOT_WAIT_SECONDS,
        apply_clickhouse_kill_switch=False,
        allow_team_bypass=False,
    )


_PROJECT_RENDER_LIMIT = _render_limit(
    "email_document_render_per_project",
    MAX_CONCURRENT_RENDERS_PER_PROJECT,
    "email_document:render:per-project:{team_id}",
)
_GLOBAL_RENDER_LIMIT = _render_limit(
    "email_document_render_global", MAX_CONCURRENT_RENDERS, "email_document:render:all"
)


@contextmanager
def _render_slot(team_id: int) -> Iterator[None]:
    task_id = generate_short_id()
    try:
        with _PROJECT_RENDER_LIMIT.run(team_id=team_id, task_id=task_id):
            with _GLOBAL_RENDER_LIMIT.run(team_id=team_id, task_id=task_id):
                yield
    except ConcurrencyLimitExceeded as e:
        raise EmailDocumentRenderBusy(RENDER_SLOT_RETRY_AFTER_SECONDS) from e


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


def render_email_document(doc: dict[str, Any], *, team_id: int) -> RenderedEmailDocument:
    """Raises InvalidEmailDocument when the editor couldn't open the document, EmailDocumentRenderBusy when too many
    renders run already, or EmailDocumentRenderError when the renderer itself failed, which is a fault of the deployment
    rather than of the document."""
    problem = document_size_problem(doc) or _page_style_problem(doc)
    if problem:
        raise InvalidEmailDocument([problem])
    payload = json.dumps({"doc": doc, "siteUrl": settings.SITE_URL}).encode()
    with _render_slot(team_id):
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
