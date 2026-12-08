from uuid import UUID


def otel_trace_id(trace_id: str) -> str | None:
    """The OpenTelemetry trace id a string stands for, as lowercase hex, or None when it stands for none.

    OTel ingestion writes the id as 32 hex characters, and the LLM gateway writes the same bytes as a hyphenated
    UUID. All zeros is OpenTelemetry's "no id" value.
    """
    try:
        value = UUID(trace_id)
    except ValueError:
        return None
    return value.hex if value.int else None
