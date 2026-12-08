from collections.abc import Mapping

from pydantic import JsonValue

from products.feature_flags.backend.types import PropertyFilterType


def without_flag_dependency_labels(filters: JsonValue) -> JsonValue:
    """``filters`` without the ``label`` of any flag dependency, at every depth.

    A flag dependency's label holds the depended-on flag's key, and a reader denied that flag must not
    see it. The walk reads every mapping, so it covers each config format without knowing where it keeps
    its properties.
    """
    if isinstance(filters, Mapping):
        is_flag_dependency = filters.get("type") == PropertyFilterType.FLAG
        return {
            key: without_flag_dependency_labels(value)
            for key, value in filters.items()
            if not (is_flag_dependency and key == "label")
        }
    if isinstance(filters, list):
        return [without_flag_dependency_labels(item) for item in filters]
    return filters
