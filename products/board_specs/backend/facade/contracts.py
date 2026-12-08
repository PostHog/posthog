"""The limits a stored `dashboard-v2` board document must meet, and the error raised when it doesn't."""

# A board document is stored as the client sends it. Only its size and schema version are checked, so a malformed
# tile still saves and the scene shows it as an error tile.
MAX_BOARD_SPEC_BYTES = 1_000_000
MAX_BOARD_DESCRIPTION_LENGTH = 400
CURRENT_SCHEMA_VERSION = 2


class BoardSpecInvalid(Exception):
    """The board document is not one this code can read, or is over the size cap. The message says why."""
