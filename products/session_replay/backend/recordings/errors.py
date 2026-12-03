from products.session_replay.backend.facade.contracts import (  # noqa: F401 -- replay code imports them from here
    RecordingApiConfigurationError,
    RecordingDeletedError,
)


class BlockFetchError(Exception):
    pass


class BlockNotFoundError(BlockFetchError):
    """recording-api answered 404, so a retry cannot succeed."""


class FileFetchError(Exception):
    pass


class FileUploadError(Exception):
    pass
