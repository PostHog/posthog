class BlockFetchError(Exception):
    pass


class BlockNotFoundError(BlockFetchError):
    """recording-api answered 404, so a retry cannot succeed."""


class FileFetchError(Exception):
    pass


class FileUploadError(Exception):
    pass
