import re
from typing import Any
from urllib.parse import urlsplit

from requests import HTTPError

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.temporal.data_imports.sources.common.http import (
    default_request_timeout,
    make_tracked_session,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.salesforce.auth import SalesforceAuth

OBJECT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
# Only DNS label characters: `urlsplit` keeps characters such as a backslash in the host that the HTTP client
# treats as the end of the authority, so a suffix check alone could send credentials elsewhere.
SALESFORCE_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+salesforce\.com", re.ASCII)
UPDATE_FIELDS = ("SystemModstamp", "LastModifiedDate")
UNSUPPORTED_OBJECT = "This Salesforce object does not support this sync. Check its query permissions and sync settings."
INVALID_ORIGIN = "The Salesforce connection has an invalid instance address. Reconnect the source."


class UnsupportedSalesforceObject(ValueError):
    pass


def salesforce_origin(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(INVALID_ORIGIN)
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise ValueError(INVALID_ORIGIN) from None
    host = parsed.hostname
    if (
        parsed.scheme != "https"
        or not host
        or not SALESFORCE_HOST.fullmatch(host)
        or parsed.netloc.lower() != host
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(INVALID_ORIGIN)
    return f"https://{host}"


@frozen
class SalesforceObject:
    name: str
    label: str | None = None
    incremental_fields: tuple[str, ...] = ()


class SalesforceMetadata:
    def __init__(self, auth: SalesforceAuth, api_version: str) -> None:
        if not re.fullmatch(r"v[0-9]+\.[0-9]+", api_version):
            raise ValueError("Invalid Salesforce API version")
        self.auth = auth
        self.sobjects_url = f"{salesforce_origin(auth.instance_url)}/services/data/{api_version}/sobjects"

    def _get(self, url: str) -> dict[str, Any]:
        with make_tracked_session(allow_redirects=False, capture=False) as session:
            response = session.get(url, auth=self.auth, timeout=default_request_timeout())
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("Unexpected Salesforce metadata response")
            payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Invalid Salesforce metadata response")
        return payload

    def list_objects(self) -> list[SalesforceObject]:
        objects = self._get(self.sobjects_url).get("sobjects")
        if not isinstance(objects, list):
            raise ValueError("Invalid Salesforce object catalog")
        result: list[SalesforceObject] = []
        for obj in objects:
            if not isinstance(obj, dict) or not isinstance(obj.get("queryable"), bool):
                raise ValueError("Invalid Salesforce object catalog")
            name = obj.get("name")
            if not isinstance(name, str) or not OBJECT_NAME.fullmatch(name):
                raise ValueError("Invalid Salesforce object name in catalog")
            if obj["queryable"]:
                label = obj.get("label")
                result.append(SalesforceObject(name=name, label=label if isinstance(label, str) else None))
        return result

    def describe_object(self, name: str) -> SalesforceObject:
        if not OBJECT_NAME.fullmatch(name):
            raise UnsupportedSalesforceObject(UNSUPPORTED_OBJECT)
        try:
            payload = self._get(f"{self.sobjects_url}/{name}/describe")
        except HTTPError as e:
            # A deleted or no-longer-readable object answers 404. Skip just that object instead of
            # failing every object in the batch.
            if e.response is not None and e.response.status_code == 404:
                raise UnsupportedSalesforceObject(UNSUPPORTED_OBJECT) from e
            raise
        fields = payload.get("fields")
        if not isinstance(fields, list) or payload.get("name") != name or payload.get("queryable") is not True:
            raise UnsupportedSalesforceObject(UNSUPPORTED_OBJECT)
        by_name = {field.get("name"): field for field in fields if isinstance(field, dict)}
        key = by_name.get("Id", {})
        if key.get("type") != "id" or key.get("filterable") is not True or key.get("sortable") is not True:
            raise UnsupportedSalesforceObject(UNSUPPORTED_OBJECT)
        incremental_fields = tuple(
            field
            for field in UPDATE_FIELDS
            if by_name.get(field, {}).get("type") == "datetime"
            and by_name[field].get("filterable") is True
            and by_name[field].get("nillable") is not True
        )
        label = payload.get("label")
        return SalesforceObject(
            name=name, label=label if isinstance(label, str) else None, incremental_fields=incremental_fields
        )
