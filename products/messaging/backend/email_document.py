import os
import json
import subprocess
from pathlib import Path
from typing import Any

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
# A page style repeats into every block, so a small document can render far larger than itself.
MAX_RENDERED_BYTES = 5_000_000


def document_size_problem(value: Any, *, check_size: bool = True) -> str | None:
    """Why a document, or a node or patch for one, is too big or too deep to take, or None when it isn't."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_DOCUMENT_DEPTH:
            return f"The email document is nested more than {MAX_DOCUMENT_DEPTH} levels deep."
        children = node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()
        stack.extend((child, depth + 1) for child in children if isinstance(child, dict | list))
    if check_size and len(json.dumps(value)) > MAX_DOCUMENT_BYTES:
        return f"The email document is larger than {MAX_DOCUMENT_BYTES // 1000} KB."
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
    problem = document_size_problem(doc)
    if problem:
        raise InvalidEmailDocument([problem])
    try:
        result = subprocess.run(
            RENDERER_COMMAND,
            # Social icons link to images on this instance, and a server render has no page to take its address from.
            input=json.dumps({"doc": doc, "siteUrl": settings.SITE_URL}).encode(),
            capture_output=True,
            # The renderer reads only stdin, so it gets none of the app's settings or credentials.
            env={"PATH": os.environ.get("PATH", "")},
            timeout=RENDER_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise EmailDocumentRenderError(f"The email renderer didn't run: {e}") from e
    if result.returncode != 0:
        raise EmailDocumentRenderError(result.stderr.decode(errors="replace").strip()[:500] or "unknown error")
    if len(result.stdout) > MAX_RENDERED_BYTES:
        raise InvalidEmailDocument([f"The email renders larger than {MAX_RENDERED_BYTES // 1_000_000} MB."])
    try:
        output = json.loads(result.stdout)
    except ValueError as e:
        raise EmailDocumentRenderError(f"The email renderer printed something other than JSON: {e}") from e
    if not isinstance(output, dict):
        raise EmailDocumentRenderError("The email renderer printed something other than an object.")
    if output.get("problems"):
        raise InvalidEmailDocument([str(problem) for problem in output["problems"]])
    if not output.get("design") or not output.get("html"):
        raise InvalidEmailDocument(["The document has no content to send."])
    return RenderedEmailDocument(html=output["html"], text=output.get("text") or "", design=output["design"])
