from ..core.table import quote_identifier as _quote_identifier


def quote_identifier(name: str) -> str:
    return _quote_identifier(name, "`")
