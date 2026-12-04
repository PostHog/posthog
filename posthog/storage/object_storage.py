import abc
import threading
from collections.abc import Callable, Iterator
from typing import IO, Any, Optional, Union
from urllib.parse import urlparse

from django.conf import settings

import structlog

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

logger = structlog.get_logger(__name__)

MULTIPART_MIN_PART_BYTES = 5 * 1024 * 1024


class ObjectStorageError(Exception):
    pass


class ObjectStorageRangeNotSatisfiable(ObjectStorageError):
    def __init__(self, object_size: int | None = None) -> None:
        super().__init__("range not satisfiable")
        self.object_size = object_size


@frozen
class StoredObjectSummary:
    key: str
    etag: str | None
    size: int


@frozen
class StoredObjectStream:
    chunks: Iterator[bytes]
    close: Callable[[], None]
    content_type: str | None
    content_length: int | None
    content_range: str | None


class ObjectStorageClient(metaclass=abc.ABCMeta):
    """Just because the full S3 API is available doesn't mean we should use it all"""

    @abc.abstractmethod
    def head_bucket(self, bucket: str) -> bool:
        pass

    @abc.abstractmethod
    def head_object(self, bucket: str, file_key: str) -> Optional[dict]:
        pass

    @abc.abstractmethod
    def head_object_strict(self, bucket: str, file_key: str) -> Optional[dict]:
        pass

    @abc.abstractmethod
    def get_presigned_url(
        self,
        bucket: str,
        file_key: str,
        expiration: int = 3600,
        content_type: Optional[str] = None,
        content_disposition: Optional[str] = None,
    ) -> Optional[str]:
        pass

    @abc.abstractmethod
    def get_presigned_post(
        self, bucket: str, file_key: str, conditions: list[Any], expiration: int = 3600
    ) -> Optional[dict]:
        pass

    @abc.abstractmethod
    def get_presigned_put(
        self, bucket: str, file_key: str, content_length: Optional[int] = None, expiration: int = 3600
    ) -> Optional[str]:
        pass

    @abc.abstractmethod
    def list_objects(self, bucket: str, prefix: str) -> Optional[list[str]]:
        pass

    @abc.abstractmethod
    def list_object_summaries(self, bucket: str, prefix: str, *, limit: int | None = None) -> list[StoredObjectSummary]:
        """Every object under `prefix`, or the first `limit`: empty for an empty prefix, ObjectStorageError on failure."""
        pass

    @abc.abstractmethod
    def iter_keys(self, bucket: str, prefix: str, *, page_size: int = 1000) -> Iterator[str]:
        """Yield every key under the prefix, one listing page at a time. Raises ObjectStorageError on any failure."""
        pass

    @abc.abstractmethod
    def read(self, bucket: str, key: str, *, missing_ok: bool = False) -> Optional[str]:
        pass

    @abc.abstractmethod
    def read_bytes(self, bucket: str, key: str, *, missing_ok: bool = False) -> Optional[bytes]:
        pass

    @abc.abstractmethod
    def read_object(self, bucket: str, key: str, *, missing_ok: bool = False) -> Optional[tuple[bytes, Optional[str]]]:
        pass

    @abc.abstractmethod
    def open_object(
        self, bucket: str, key: str, *, byte_range: str | None = None, chunk_size: int = 1_048_576
    ) -> StoredObjectStream | None:
        """The object's body as a stream of chunks, or None when it does not exist.

        The caller must call `close` on the result."""

    def read_bytes_tail(self, bucket: str, key: str, max_bytes: int) -> Optional[bytes]:
        """The last `max_bytes` of an object, or None when it does not exist."""
        content = self.read_bytes(bucket, key, missing_ok=True)
        return None if content is None else content[-max_bytes:]

    @abc.abstractmethod
    def tag(self, bucket: str, key: str, tags: dict[str, str]) -> None:
        pass

    @abc.abstractmethod
    def write(self, bucket: str, key: str, content: Union[str, bytes], extras: dict | None) -> None:
        pass

    @abc.abstractmethod
    def append(self, bucket: str, key: str, content: bytes, *, separator: bytes) -> bool:
        """Not atomic: callers serialize appends to one key. Returns whether this call created the object."""
        pass

    @abc.abstractmethod
    def write_stream(self, bucket: str, key: str, fileobj: IO[bytes], extras: dict | None = None) -> None:
        pass

    @abc.abstractmethod
    def write_from_file(self, bucket: str, key: str, file_path: str) -> None:
        pass

    @abc.abstractmethod
    def copy_objects(self, bucket: str, source_prefix: str, target_prefix: str) -> int | None:
        """
        Copy objects from one prefix to another. Returns the number of objects copied.
        """
        pass

    @abc.abstractmethod
    def copy(self, bucket: str, source_key: str, target_key: str) -> None:
        pass

    @abc.abstractmethod
    def delete(self, bucket: str, key: str) -> None:
        pass

    @abc.abstractmethod
    def delete_objects(self, bucket: str, keys: list[str]) -> list[str]:
        pass


class UnavailableStorage(ObjectStorageClient):
    def head_bucket(self, bucket: str):
        return False

    def head_object(self, bucket: str, file_key: str):
        return None

    def head_object_strict(self, bucket: str, file_key: str) -> Optional[dict]:
        raise ObjectStorageError("object storage is unavailable")

    def get_presigned_url(
        self,
        bucket: str,
        file_key: str,
        expiration: int = 3600,
        content_type: Optional[str] = None,
        content_disposition: Optional[str] = None,
    ) -> Optional[str]:
        pass

    def get_presigned_post(
        self, bucket: str, file_key: str, conditions: list[Any], expiration: int = 3600
    ) -> Optional[dict]:
        pass

    def get_presigned_put(
        self, bucket: str, file_key: str, content_length: Optional[int] = None, expiration: int = 3600
    ) -> Optional[str]:
        pass

    def list_objects(self, bucket: str, prefix: str) -> Optional[list[str]]:
        pass

    def list_object_summaries(self, bucket: str, prefix: str, *, limit: int | None = None) -> list[StoredObjectSummary]:
        raise ObjectStorageError("object storage is unavailable")

    def iter_keys(self, bucket: str, prefix: str, *, page_size: int = 1000) -> Iterator[str]:
        # This raises instead of yielding nothing, because an empty listing tells the caller that the prefix holds no keys.
        raise ObjectStorageError("object storage is unavailable")

    def read(self, bucket: str, key: str, *, missing_ok: bool = False) -> Optional[str]:
        return None

    def read_bytes(self, bucket: str, key: str, *, missing_ok: bool = False) -> Optional[bytes]:
        return None

    def read_object(self, bucket: str, key: str, *, missing_ok: bool = False) -> Optional[tuple[bytes, Optional[str]]]:
        return None

    def open_object(
        self, bucket: str, key: str, *, byte_range: str | None = None, chunk_size: int = 1_048_576
    ) -> StoredObjectStream | None:
        return None

    def tag(self, bucket: str, key: str, tags: dict[str, str]) -> None:
        pass

    def write(self, bucket: str, key: str, content: Union[str, bytes], extras: dict | None) -> None:
        pass

    def append(self, bucket: str, key: str, content: bytes, *, separator: bytes) -> bool:
        return False

    def write_stream(self, bucket: str, key: str, fileobj: IO[bytes], extras: dict | None = None) -> None:
        pass

    def write_from_file(self, bucket: str, key: str, file_path: str) -> None:
        pass

    def copy_objects(self, bucket: str, source_prefix: str, target_prefix: str) -> int | None:
        pass

    def copy(self, bucket: str, source_key: str, target_key: str) -> None:
        pass

    def delete(self, bucket: str, key: str) -> None:
        pass

    def delete_objects(self, bucket: str, keys: list[str]) -> list[str]:
        return []


class ObjectStorage(ObjectStorageClient):
    def __init__(self, aws_client, presigned_client=None) -> None:
        self.aws_client = aws_client
        self.presigned_client = presigned_client or aws_client

    def head_bucket(self, bucket: str) -> bool:
        try:
            return bool(self.aws_client.head_bucket(Bucket=bucket))
        except Exception as e:
            logger.warn("object_storage.health_check_failed", bucket=bucket, error=e)
            return False

    def head_object(self, bucket: str, file_key) -> Optional[dict]:
        try:
            return self.aws_client.head_object(Bucket=bucket, Key=file_key)
        except Exception as e:
            logger.warn("object_storage.head_object_failed", bucket=bucket, file_key=file_key, error=e)
            return None

    def head_object_strict(self, bucket: str, file_key: str) -> Optional[dict]:
        from botocore.exceptions import ClientError  # noqa: PLC0415 — keeps the heavy dep off the import path

        try:
            return self.aws_client.head_object(Bucket=bucket, Key=file_key)
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            status_code = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if error_code in {"404", "NoSuchKey", "NotFound"} or status_code == 404:
                return None
            logger.exception("object_storage.head_object_failed", bucket=bucket, file_key=file_key, error=e)
            capture_exception(e)
            raise ObjectStorageError("head_object failed") from e
        except Exception as e:
            logger.exception("object_storage.head_object_failed", bucket=bucket, file_key=file_key, error=e)
            capture_exception(e)
            raise ObjectStorageError("head_object failed") from e

    def get_presigned_url(
        self,
        bucket: str,
        file_key: str,
        expiration: int = 3600,
        content_type: Optional[str] = None,
        content_disposition: Optional[str] = None,
    ) -> Optional[str]:
        try:
            params: dict[str, str] = {"Bucket": bucket, "Key": file_key}
            if content_type:
                params["ResponseContentType"] = content_type
            if content_disposition:
                params["ResponseContentDisposition"] = content_disposition
            return self.presigned_client.generate_presigned_url(
                ClientMethod="get_object",
                Params=params,
                ExpiresIn=expiration,
                HttpMethod="GET",
            )
        except Exception as e:
            logger.exception("object_storage.get_presigned_url_failed", file_name=file_key, error=e)
            capture_exception(e)
            return None

    def get_presigned_post(
        self, bucket: str, file_key: str, conditions: list[Any], expiration: int = 3600
    ) -> Optional[dict]:
        try:
            return self.presigned_client.generate_presigned_post(
                bucket, file_key, Conditions=conditions, ExpiresIn=expiration
            )
        except Exception as e:
            logger.exception("object_storage.get_presigned_post_failed", file_name=file_key, error=e)
            capture_exception(e)
            return None

    def get_presigned_put(
        self, bucket: str, file_key: str, content_length: Optional[int] = None, expiration: int = 3600
    ) -> Optional[str]:
        try:
            params: dict[str, Any] = {"Bucket": bucket, "Key": file_key}
            if content_length is not None:
                # Signing `content-length` puts it in the SigV4 canonical request, so storage
                # refuses a body of any other size. It is exact, not a range like a POST policy's
                # `content-length-range`, so the caller must know the byte count up front.
                params["ContentLength"] = content_length
            return self.presigned_client.generate_presigned_url(
                ClientMethod="put_object",
                Params=params,
                ExpiresIn=expiration,
                HttpMethod="PUT",
            )
        except Exception as e:
            logger.exception("object_storage.get_presigned_put_failed", file_name=file_key, error=e)
            capture_exception(e)
            return None

    def list_objects(self, bucket: str, prefix: str) -> Optional[list[str]]:
        try:
            s3_response = self.aws_client.list_objects_v2(Bucket=bucket, Prefix=prefix)
            if s3_response.get("Contents"):
                return [obj["Key"] for obj in s3_response["Contents"]]
            else:
                logger.info("object_storage.no_contents_found_list_objects_in_bucket", bucket=bucket, prefix=prefix)
                return None
        except Exception as e:
            logger.exception(
                "object_storage.list_objects_failed",
                bucket=bucket,
                prefix=prefix,
                error=e,
            )
            capture_exception(e)
            return None

    def list_object_summaries(self, bucket: str, prefix: str, *, limit: int | None = None) -> list[StoredObjectSummary]:
        summaries: list[StoredObjectSummary] = []
        request: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
        try:
            while True:
                response = self.aws_client.list_objects_v2(**request)
                summaries.extend(
                    StoredObjectSummary(key=obj["Key"], etag=obj.get("ETag"), size=int(obj.get("Size", 0)))
                    for obj in response.get("Contents") or []
                )
                if limit is not None and len(summaries) >= limit:
                    return summaries[:limit]
                token = response.get("NextContinuationToken")
                if not response.get("IsTruncated") or not token:
                    return summaries
                request["ContinuationToken"] = token
        except Exception as e:
            logger.exception("object_storage.list_object_summaries_failed", bucket=bucket, prefix=prefix, error=e)
            capture_exception(e)
            raise ObjectStorageError("list_objects failed") from e

    def iter_keys(self, bucket: str, prefix: str, *, page_size: int = 1000) -> Iterator[str]:
        pages = self.aws_client.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix=prefix, PaginationConfig={"PageSize": page_size}
        )
        try:
            for page in pages:
                for obj in page.get("Contents", []):
                    yield obj["Key"]
        except Exception as e:
            logger.exception("object_storage.iter_keys_failed", bucket=bucket, prefix=prefix, error=e)
            capture_exception(e)
            raise ObjectStorageError("list failed") from e

    def read(self, bucket: str, key: str, *, missing_ok: bool = False) -> Optional[str]:
        object_bytes = self.read_bytes(bucket, key, missing_ok=missing_ok)
        if object_bytes:
            return object_bytes.decode("utf-8")
        else:
            return None

    def read_bytes(self, bucket: str, key: str, *, missing_ok: bool = False) -> Optional[bytes]:
        result = self.read_object(bucket, key, missing_ok=missing_ok)
        return None if result is None else result[0]

    def read_bytes_tail(self, bucket: str, key: str, max_bytes: int) -> Optional[bytes]:
        from botocore.exceptions import ClientError  # noqa: PLC0415 — keeps the heavy dep off the import path

        try:
            # A suffix range returns the whole object when it is shorter than max_bytes.
            return self.aws_client.get_object(Bucket=bucket, Key=key, Range=f"bytes=-{max_bytes}")["Body"].read()
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                return None
            raise ObjectStorageError("read failed") from e

    def read_object(self, bucket: str, key: str, *, missing_ok: bool = False) -> Optional[tuple[bytes, Optional[str]]]:
        from botocore.exceptions import ClientError  # noqa: PLC0415 — keeps the heavy dep off the import path

        s3_response = {}
        try:
            s3_response = self.aws_client.get_object(Bucket=bucket, Key=key)
            return s3_response["Body"].read(), s3_response.get("ContentType")
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            if error_code == "NoSuchKey" and missing_ok:
                return None
            logger.exception(
                "object_storage.read_failed",
                bucket=bucket,
                file_name=key,
                error=e,
            )
            capture_exception(e)
            raise ObjectStorageError("read failed") from e
        except Exception as e:
            logger.exception(
                "object_storage.read_failed",
                bucket=bucket,
                file_name=key,
                error=e,
                s3_response=s3_response,
            )
            capture_exception(e)
            raise ObjectStorageError("read failed") from e

    def open_object(
        self, bucket: str, key: str, *, byte_range: str | None = None, chunk_size: int = 1_048_576
    ) -> StoredObjectStream | None:
        from botocore.exceptions import ClientError  # noqa: PLC0415 — keeps the heavy dep off the import path

        request: dict[str, Any] = {"Bucket": bucket, "Key": key}
        if byte_range is not None:
            request["Range"] = byte_range
        try:
            response = self.aws_client.get_object(**request)
            body = response["Body"]
            content_length = response.get("ContentLength")
            return StoredObjectStream(
                chunks=body.iter_chunks(chunk_size),
                close=body.close,
                content_type=response.get("ContentType"),
                content_length=int(content_length) if content_length is not None else None,
                content_range=response.get("ContentRange"),
            )
        except ClientError as e:
            error = e.response.get("Error", {})
            error_code = error.get("Code")
            if error_code == "NoSuchKey":
                return None
            if error_code == "InvalidRange":
                object_size = str(error.get("ActualObjectSize", ""))
                raise ObjectStorageRangeNotSatisfiable(int(object_size) if object_size.isdigit() else None) from e
            logger.exception("object_storage.open_failed", bucket=bucket, file_name=key, error=e)
            capture_exception(e)
            raise ObjectStorageError("open failed") from e
        except Exception as e:
            logger.exception("object_storage.open_failed", bucket=bucket, file_name=key, error=e)
            capture_exception(e)
            raise ObjectStorageError("open failed") from e

    def tag(self, bucket: str, key: str, tags: dict[str, str]) -> None:
        try:
            self.aws_client.put_object_tagging(
                Bucket=bucket,
                Key=key,
                Tagging={"TagSet": [{"Key": k, "Value": v} for k, v in tags.items()]},
            )
        except Exception as e:
            logger.exception("object_storage.tag_failed", bucket=bucket, file_name=key, error=e)
            capture_exception(e)
            raise ObjectStorageError("tag failed") from e

    def write(self, bucket: str, key: str, content: Union[str, bytes], extras: dict | None) -> None:
        s3_response = {}
        try:
            s3_response = self.aws_client.put_object(Bucket=bucket, Body=content, Key=key, **(extras or {}))
        except Exception as e:
            logger.exception(
                "object_storage.write_failed",
                bucket=bucket,
                file_name=key,
                error=e,
                s3_response=s3_response,
            )
            capture_exception(e)
            raise ObjectStorageError("write failed") from e

    def _get_object_or_none(self, bucket: str, key: str) -> dict | None:
        from botocore.exceptions import ClientError  # noqa: PLC0415 — keeps the heavy dep off the import path

        try:
            return self.aws_client.get_object(Bucket=bucket, Key=key)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                return None
            raise

    def _append_by_part_copy(self, bucket: str, key: str, content: bytes) -> None:
        upload_id = self.aws_client.create_multipart_upload(Bucket=bucket, Key=key)["UploadId"]
        try:
            existing_part = self.aws_client.upload_part_copy(
                Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=1, CopySource={"Bucket": bucket, "Key": key}
            )
            new_part = self.aws_client.upload_part(
                Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=2, Body=content
            )
            self.aws_client.complete_multipart_upload(
                Bucket=bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={
                    "Parts": [
                        {"PartNumber": 1, "ETag": existing_part["CopyPartResult"]["ETag"]},
                        {"PartNumber": 2, "ETag": new_part["ETag"]},
                    ]
                },
            )
        except Exception:
            self.aws_client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
            raise

    def _try_append_by_part_copy(self, bucket: str, key: str, suffix: bytes, existing_length: int) -> bool:
        try:
            self._append_by_part_copy(bucket, key, suffix)
            return True
        except Exception as e:
            logger.warning("object_storage.append_by_part_copy_failed", bucket=bucket, file_name=key, error=e)
            capture_exception(e)
        head = self.head_object(bucket, key)
        return head is not None and head["ContentLength"] == existing_length + len(suffix)

    def append(self, bucket: str, key: str, content: bytes, *, separator: bytes) -> bool:
        try:
            existing = self._get_object_or_none(bucket, key)
            if existing is not None and existing["ContentLength"] >= MULTIPART_MIN_PART_BYTES:
                existing["Body"].close()
                if self._try_append_by_part_copy(bucket, key, separator + content, existing["ContentLength"]):
                    return False
                existing = self._get_object_or_none(bucket, key)
            existing_content = existing["Body"].read() if existing is not None else b""
            body = b"".join((existing_content, separator, content)) if existing_content else content
            self.aws_client.put_object(Bucket=bucket, Key=key, Body=body)
            return not existing_content
        except Exception as e:
            logger.exception("object_storage.append_failed", bucket=bucket, file_name=key, error=e)
            capture_exception(e)
            raise ObjectStorageError("append failed") from e

    def write_stream(self, bucket: str, key: str, fileobj: IO[bytes], extras: dict | None = None) -> None:
        """
        Stream an upload straight from a binary file-like object. Peak memory is
        bounded by boto3's chunk size rather than the size of the payload — use
        this when the source is a network stream (e.g. `requests.get(stream=True).raw`)
        instead of buffering the whole body before calling `write()`.
        """
        try:
            self.aws_client.upload_fileobj(
                Fileobj=fileobj,
                Bucket=bucket,
                Key=key,
                ExtraArgs=extras or {},
            )
        except Exception as e:
            logger.exception(
                "object_storage.write_stream_failed",
                bucket=bucket,
                file_name=key,
                error=e,
            )
            capture_exception(e)
            raise ObjectStorageError("write_stream failed") from e

    def write_from_file(self, bucket: str, key: str, file_path: str) -> None:
        """Upload a file to S3 by streaming from disk."""
        try:
            self.aws_client.upload_file(Filename=file_path, Bucket=bucket, Key=key)
        except Exception as e:
            logger.exception(
                "object_storage.write_from_file_failed",
                bucket=bucket,
                file_name=key,
                file_path=file_path,
                error=e,
            )
            capture_exception(e)
            raise ObjectStorageError("write_from_file failed") from e

    def copy_objects(self, bucket: str, source_prefix: str, target_prefix: str) -> int | None:
        try:
            source_objects = self.list_objects(bucket, source_prefix) or []

            for object_key in source_objects:
                copy_source = {"Bucket": bucket, "Key": object_key}
                target = object_key.replace(source_prefix.rstrip("/"), target_prefix)
                self.aws_client.copy(copy_source, bucket, target)

            return len(source_objects)
        except Exception as e:
            logger.exception(
                "object_storage.copy_objects_failed",
                source_prefix=source_prefix,
                target_prefix=target_prefix,
                error=e,
            )
            capture_exception(e)
            return None

    def copy(self, bucket: str, source_key: str, target_key: str) -> None:
        try:
            self.aws_client.copy({"Bucket": bucket, "Key": source_key}, bucket, target_key)
        except Exception as e:
            logger.exception(
                "object_storage.copy_failed",
                bucket=bucket,
                source_key=source_key,
                target_key=target_key,
                error=e,
            )
            capture_exception(e)
            raise ObjectStorageError("copy failed") from e

    def delete(self, bucket: str, key: str) -> None:
        response = {}
        try:
            response = self.aws_client.delete_object(Bucket=bucket, Key=key)
        except Exception as e:
            logger.exception("object_storage.delete_failed", bucket=bucket, key=key, error=e, s3_response=response)
            capture_exception(e)
            raise ObjectStorageError("delete failed") from e

    def delete_objects(self, bucket: str, keys: list[str]) -> list[str]:
        failed_keys: list[str] = []

        for index in range(0, len(keys), 1000):
            chunk = keys[index : index + 1000]
            if not chunk:
                continue

            response = {}
            try:
                response = self.aws_client.delete_objects(
                    Bucket=bucket,
                    Delete={"Objects": [{"Key": key} for key in chunk], "Quiet": True},
                )
                failed_keys.extend(error["Key"] for error in response.get("Errors", []))
            except Exception as e:
                logger.exception(
                    "object_storage.delete_objects_failed",
                    bucket=bucket,
                    keys_count=len(chunk),
                    error=e,
                    s3_response=response,
                )
                capture_exception(e)
                failed_keys.extend(chunk)

        return failed_keys


_client: ObjectStorageClient = UnavailableStorage()


def is_usable_endpoint(endpoint: str | None) -> bool:
    """A usable endpoint is a syntactically valid URL with no unsubstituted ${...} deployment placeholders."""
    if not endpoint or "${" in endpoint:
        return False
    parsed = urlparse(endpoint)
    return bool(parsed.scheme and parsed.netloc)


def object_storage_client() -> ObjectStorageClient:
    global _client

    if not settings.OBJECT_STORAGE_ENABLED:
        _client = UnavailableStorage()
    elif isinstance(_client, UnavailableStorage):
        # boto3/botocore are imported at call time: this module is on the django.setup() path
        # (hypercache -> group_type_mapping) and the SDK costs ~40ms that non-S3 processes never need.
        from boto3 import client  # noqa: PLC0415 — keeps the heavy dep off the import path
        from botocore.client import Config  # noqa: PLC0415 — keeps the heavy dep off the import path

        s3_config = Config(
            signature_version="s3v4",
            connect_timeout=1,
            # Bounds socket inactivity, not total transfer time, so slow-but-flowing large
            # objects still complete; the botocore default leaves callers blocked for 60s
            # when the store accepts a connection but stops sending bytes.
            read_timeout=5,
            retries={"max_attempts": 1},
        )
        aws_client = client(
            "s3",
            endpoint_url=settings.OBJECT_STORAGE_ENDPOINT,
            aws_access_key_id=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
            aws_secret_access_key=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
            config=s3_config,
            region_name=settings.OBJECT_STORAGE_REGION,
        )
        presigned_client = None
        public_endpoint = settings.OBJECT_STORAGE_PUBLIC_ENDPOINT
        if public_endpoint != settings.OBJECT_STORAGE_ENDPOINT:
            # A misconfigured public endpoint (e.g. an unsubstituted `${POSTHOG_DOMAIN}`
            # deployment template literal) must never take down the read path: every reader
            # routes through this factory, and boto3 raises `ValueError` when handed an
            # invalid endpoint. Validate up front and degrade to the internal client so
            # presigned URLs lose their public host but reads keep working.
            if is_usable_endpoint(public_endpoint):
                try:
                    presigned_client = client(
                        "s3",
                        endpoint_url=public_endpoint,
                        aws_access_key_id=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                        aws_secret_access_key=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                        config=s3_config,
                        region_name=settings.OBJECT_STORAGE_REGION,
                    )
                except Exception as e:
                    logger.exception("object_storage.invalid_public_endpoint", endpoint=public_endpoint, error=e)
                    capture_exception(e)
            else:
                # The Django system check only fails `manage.py`-style startup; gunicorn/ASGI
                # workers skip it, so capture here too to surface the bad config in Sentry.
                error = ValueError(f"Invalid OBJECT_STORAGE_PUBLIC_ENDPOINT: {public_endpoint!r}")
                logger.error("object_storage.invalid_public_endpoint", endpoint=public_endpoint, error=error)
                capture_exception(error)
        _client = ObjectStorage(aws_client, presigned_client)

    return _client


def write(file_name: str, content: Union[str, bytes], extras: dict | None = None, bucket: str | None = None) -> None:
    return object_storage_client().write(
        bucket=bucket or settings.OBJECT_STORAGE_BUCKET,
        key=file_name,
        content=content,
        extras=extras,
    )


def append(file_name: str, content: bytes, *, separator: bytes, bucket: str | None = None) -> bool:
    return object_storage_client().append(
        bucket=bucket or settings.OBJECT_STORAGE_BUCKET, key=file_name, content=content, separator=separator
    )


def write_from_file(file_name: str, file_path: str, bucket: str | None = None) -> None:
    return object_storage_client().write_from_file(
        bucket=bucket or settings.OBJECT_STORAGE_BUCKET,
        key=file_name,
        file_path=file_path,
    )


def write_stream(file_name: str, fileobj: IO[bytes], extras: dict | None = None, bucket: str | None = None) -> None:
    return object_storage_client().write_stream(
        bucket=bucket or settings.OBJECT_STORAGE_BUCKET,
        key=file_name,
        fileobj=fileobj,
        extras=extras,
    )


def delete(file_name: str, bucket: str | None = None) -> None:
    return object_storage_client().delete(bucket=bucket or settings.OBJECT_STORAGE_BUCKET, key=file_name)


def delete_objects(file_names: list[str], bucket: str | None = None) -> list[str]:
    return object_storage_client().delete_objects(bucket=bucket or settings.OBJECT_STORAGE_BUCKET, keys=file_names)


def tag(file_name: str, tags: dict[str, str]) -> None:
    return object_storage_client().tag(bucket=settings.OBJECT_STORAGE_BUCKET, key=file_name, tags=tags)


def read(file_name: str, bucket: str | None = None, *, missing_ok: bool = False) -> Optional[str]:
    return object_storage_client().read(
        bucket=bucket or settings.OBJECT_STORAGE_BUCKET, key=file_name, missing_ok=missing_ok
    )


def read_bytes(file_name: str, bucket: str | None = None, *, missing_ok: bool = False) -> Optional[bytes]:
    bucket = bucket or settings.OBJECT_STORAGE_BUCKET
    return object_storage_client().read_bytes(bucket, file_name, missing_ok=missing_ok)


def read_bytes_tail(file_name: str, max_bytes: int, bucket: str | None = None) -> Optional[bytes]:
    return object_storage_client().read_bytes_tail(bucket or settings.OBJECT_STORAGE_BUCKET, file_name, max_bytes)


def read_object(
    file_name: str, bucket: str | None = None, *, missing_ok: bool = False
) -> Optional[tuple[bytes, Optional[str]]]:
    bucket = bucket or settings.OBJECT_STORAGE_BUCKET
    return object_storage_client().read_object(bucket, file_name, missing_ok=missing_ok)


def open_object(
    file_name: str, bucket: str | None = None, *, byte_range: str | None = None
) -> StoredObjectStream | None:
    bucket = bucket or settings.OBJECT_STORAGE_BUCKET
    return object_storage_client().open_object(bucket, file_name, byte_range=byte_range)


def list_objects(prefix: str, bucket: str | None = None) -> Optional[list[str]]:
    return object_storage_client().list_objects(bucket=bucket or settings.OBJECT_STORAGE_BUCKET, prefix=prefix)


def list_object_summaries(
    prefix: str, bucket: str | None = None, *, limit: int | None = None
) -> list[StoredObjectSummary]:
    return object_storage_client().list_object_summaries(
        bucket=bucket or settings.OBJECT_STORAGE_BUCKET, prefix=prefix, limit=limit
    )


def iter_keys(prefix: str, bucket: str | None = None, *, page_size: int = 1000) -> Iterator[str]:
    return object_storage_client().iter_keys(
        bucket=bucket or settings.OBJECT_STORAGE_BUCKET, prefix=prefix, page_size=page_size
    )


def copy_objects(source_prefix: str, target_prefix: str) -> int:
    return (
        object_storage_client().copy_objects(
            bucket=settings.OBJECT_STORAGE_BUCKET,
            source_prefix=source_prefix,
            target_prefix=target_prefix,
        )
        or 0
    )


def copy(source_key: str, target_key: str, bucket: str | None = None) -> None:
    return object_storage_client().copy(
        bucket=bucket or settings.OBJECT_STORAGE_BUCKET,
        source_key=source_key,
        target_key=target_key,
    )


def get_presigned_url(
    file_key: str,
    expiration: int = 3600,
    content_type: Optional[str] = None,
    content_disposition: Optional[str] = None,
    bucket: str | None = None,
) -> Optional[str]:
    return object_storage_client().get_presigned_url(
        bucket=bucket or settings.OBJECT_STORAGE_BUCKET,
        file_key=file_key,
        expiration=expiration,
        content_type=content_type,
        content_disposition=content_disposition,
    )


def get_presigned_post(file_key: str, conditions: list[Any], expiration: int = 3600) -> Optional[dict]:
    return object_storage_client().get_presigned_post(
        bucket=settings.OBJECT_STORAGE_BUCKET, file_key=file_key, conditions=conditions, expiration=expiration
    )


def get_presigned_put(file_key: str, content_length: Optional[int] = None, expiration: int = 3600) -> Optional[str]:
    return object_storage_client().get_presigned_put(
        bucket=settings.OBJECT_STORAGE_BUCKET,
        file_key=file_key,
        content_length=content_length,
        expiration=expiration,
    )


_accelerated_presigned_client: Optional[Any] = None
_accelerated_client_lock = threading.Lock()


def _get_accelerated_presigned_client() -> Optional[Any]:
    global _accelerated_presigned_client
    if _accelerated_presigned_client is None and settings.OBJECT_STORAGE_TRANSFER_ACCELERATION:
        with _accelerated_client_lock:
            if _accelerated_presigned_client is None:
                from boto3 import client  # noqa: PLC0415 — keeps the heavy dep off the import path
                from botocore.client import Config  # noqa: PLC0415 — keeps the heavy dep off the import path

                s3_config = Config(
                    signature_version="s3v4",
                    connect_timeout=1,
                    retries={"max_attempts": 1},
                    s3={"use_accelerate_endpoint": True},
                )
                _accelerated_presigned_client = client(
                    "s3",
                    aws_access_key_id=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
                    aws_secret_access_key=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
                    config=s3_config,
                    region_name=settings.OBJECT_STORAGE_REGION,
                )
    return _accelerated_presigned_client


@frozen
class PresignedPostPair:
    """Presigned POSTs for one upload.

    The primary targets the transfer-acceleration endpoint when it is configured and
    presigning succeeds, and the fallback then targets the standard endpoint, for
    clients whose network blocks the accelerate domain. Otherwise the primary is a
    standard-endpoint POST and the fallback is None.
    """

    primary: Optional[dict]
    fallback: Optional[dict]


@frozen
class PresignedPutPair:
    """Presigned PUTs for one upload.

    Mirrors ``PresignedPostPair``: the primary targets the transfer-acceleration endpoint when
    it is configured and presigning succeeds, and the fallback then targets the standard
    endpoint. Unlike a POST policy, a PUT carries no ``content-length-range``, so a caller that
    needs the size enforced passes ``content_length`` and storage signs that exact value.

    Cloudflare R2 and other S3-compatible stores implement presigned PUT but not presigned POST,
    so this is the only upload form that works everywhere.
    """

    primary: Optional[str]
    fallback: Optional[str]


def get_presigned_post_pair(file_key: str, conditions: list[Any], expiration: int = 3600) -> PresignedPostPair:
    accelerated = _get_accelerated_presigned_client()
    if accelerated:
        try:
            primary = accelerated.generate_presigned_post(
                settings.OBJECT_STORAGE_BUCKET, file_key, Conditions=conditions, ExpiresIn=expiration
            )
            return PresignedPostPair(
                primary=primary,
                fallback=get_presigned_post(file_key=file_key, conditions=conditions, expiration=expiration),
            )
        except Exception as e:
            logger.exception("object_storage.get_accelerated_presigned_post_failed", file_name=file_key, error=e)
            capture_exception(e)
    return PresignedPostPair(
        primary=get_presigned_post(file_key=file_key, conditions=conditions, expiration=expiration),
        fallback=None,
    )


def get_presigned_put_pair(
    file_key: str, content_length: Optional[int] = None, expiration: int = 3600
) -> PresignedPutPair:
    accelerated = _get_accelerated_presigned_client()
    if accelerated:
        try:
            params: dict[str, Any] = {"Bucket": settings.OBJECT_STORAGE_BUCKET, "Key": file_key}
            if content_length is not None:
                params["ContentLength"] = content_length
            primary = accelerated.generate_presigned_url(
                ClientMethod="put_object",
                Params=params,
                ExpiresIn=expiration,
                HttpMethod="PUT",
            )
            return PresignedPutPair(
                primary=primary,
                fallback=get_presigned_put(file_key=file_key, content_length=content_length, expiration=expiration),
            )
        except Exception as e:
            logger.exception("object_storage.get_accelerated_presigned_put_failed", file_name=file_key, error=e)
            capture_exception(e)
    return PresignedPutPair(
        primary=get_presigned_put(file_key=file_key, content_length=content_length, expiration=expiration),
        fallback=None,
    )


def head_object(file_key: str, bucket: str | None = None) -> Optional[dict]:
    return object_storage_client().head_object(file_key=file_key, bucket=bucket or settings.OBJECT_STORAGE_BUCKET)


def head_object_strict(file_key: str, bucket: str | None = None) -> Optional[dict]:
    return object_storage_client().head_object_strict(
        file_key=file_key, bucket=bucket or settings.OBJECT_STORAGE_BUCKET
    )


def health_check() -> bool:
    return object_storage_client().head_bucket(bucket=settings.OBJECT_STORAGE_BUCKET)
