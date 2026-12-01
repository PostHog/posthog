def called_tool_names(event: str, tools_called: object) -> tuple[str, ...]:
    if event != "$ai_generation" or not isinstance(tools_called, str):
        return ()
    # Spaces only, as ClickHouse `trim` strips them, so a chip names the tool the tools list and its scope name.
    return tuple(name for name in (part.strip(" ") for part in tools_called.split(",")) if name)
