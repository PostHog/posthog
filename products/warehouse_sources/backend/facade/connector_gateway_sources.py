"""What the connector gateway worker's source handler uses from this product.

Unlike `connector_gateway`, this module loads Django, `posthog` and the source classes. Only a handler that
runs in a process with Django set up may import it. The Flight process must not.
"""

from products.warehouse_sources.backend.connector_gateway.source_actions import SourceActionOutcome, run_source_action

__all__ = ["SourceActionOutcome", "run_source_action"]
