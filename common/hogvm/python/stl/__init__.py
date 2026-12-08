import re
import sys
import json
import math
import time
import random
import datetime
import functools
import itertools
import dataclasses
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, Optional

import pytz

from ..objects import is_hog_callable, is_hog_closure, is_hog_error, new_hog_error, to_hog_interval
from ..utils import (
    COST_PER_UNIT,
    MAX_JSON_INDENT,
    MAX_MEMORY,
    HogVMException,
    HogVMMemoryExceededException,
    _compile_regex,
    _require_string,
    _validate_regex_pattern,
    checked_add,
    checked_mul,
    checked_sub,
    get_nested_value,
    like,
    regex_extract,
)
from .crypto import ed25519Verify, md5, sha1, sha1HmacChain, sha256, sha256HmacBase64Key, sha256HmacChain
from .date import (
    formatDateTime,
    fromUnixTimestamp,
    fromUnixTimestampMilli,
    is_hog_date,
    is_hog_datetime,
    now,
    toDate,
    toDateTime,
    toTimeZone,
    toUnixTimestamp,
    toUnixTimestampMilli,
)
from .ip import isIPAddressInRange
from .print import backquote_escape_chars_map, print_hog_string_output, singlequote_escape_chars_map

if TYPE_CHECKING:
    from posthog.models import Team


@dataclasses.dataclass(frozen=False)
class STLFunction:
    fn: Callable[[list[Any], Optional["Team"], list[str] | None, float], Any]
    minArgs: Optional[int] = None
    maxArgs: Optional[int] = None
    # Blocks the thread on time or I/O the VM's cooperative timeout can't interrupt, so callers
    # that run untrusted Hog on a request thread (e.g. HogQL placeholders) must refuse it.
    is_blocking: bool = False
    memory_cost: Callable[[list[Any]], int] | None = None


def toString(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float):
    if isinstance(args[0], dict) and is_hog_datetime(args[0]):
        dt = datetime.datetime.fromtimestamp(args[0]["dt"], pytz.timezone(args[0]["zone"] or "UTC"))
        if args[0]["zone"] == "UTC":
            return dt.isoformat("T", "milliseconds").replace("+00:00", "") + "Z"
        return dt.isoformat("T", "milliseconds")
    elif isinstance(args[0], dict) and is_hog_date(args[0]):
        year = args[0]["year"]
        month = args[0]["month"]
        day = args[0]["day"]
        return f"{year}-{month:02d}-{day:02d}"
    elif isinstance(args[0], dict) and is_hog_error(args[0]):
        return (
            f"{args[0]['name']}({toString(args[0]['message'], team, stdout, timeout)}"
            + (f", {toString(args[0]['payload'], team, stdout, timeout)}" if "payload" in args[0] else "")
            + ")"
        )
    elif args[0] is True:
        return "true"
    elif args[0] is False:
        return "false"
    elif args[0] is None:
        return "null"
    else:
        return str(args[0])


def toInt(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float):
    try:
        if is_hog_datetime(args[0]):
            return int(args[0]["dt"])
        elif is_hog_date(args[0]):
            return (
                datetime.datetime(args[0]["year"], args[0]["month"], args[0]["day"]) - datetime.datetime(1970, 1, 1)
            ).days
        return int(args[0])
    # TypeError covers null and other unconvertible types; the TS and Rust VMs return null for those too.
    except (TypeError, ValueError):
        return None


def toFloat(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float):
    try:
        if is_hog_datetime(args[0]):
            return float(args[0]["dt"])
        elif is_hog_date(args[0]):
            return float(
                (
                    datetime.datetime(args[0]["year"], args[0]["month"], args[0]["day"]) - datetime.datetime(1970, 1, 1)
                ).days
            )
        return float(args[0])
    # TypeError covers null and other unconvertible types; the TS and Rust VMs return null for those too.
    except (TypeError, ValueError):
        return None


# ifNull is complied into JUMP instructions. Keeping the function here for backwards compatibility
def ifNull(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float):
    if args[0] is not None:
        return args[0]
    else:
        return args[1]


def empty(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float):
    if isinstance(args[0], bool) or isinstance(args[0], int) or isinstance(args[0], float):
        return False
    return not bool(args[0])


def length(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float):
    if args[0] is None:
        return None
    return len(args[0])


def sleep(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float):
    # Clamp to the VM's remaining budget (`timeout`) so a script can't pin the thread past its cap.
    time.sleep(max(0.0, min(args[0], timeout)))
    return None


def print(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float):
    if stdout is not None:
        value = " ".join(map(print_hog_string_output, args))
        stdout.append(value)
    return


def run(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> list[Any]:
    if team is None:
        return []
    from posthog.hogql.query import execute_hogql_query

    response = execute_hogql_query(query=args[0], team=team)
    return response.results


def jsonParse(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return json.loads(args[0])


def jsonStringify(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str:
    marked = set()

    def json_safe(obj):
        if isinstance(obj, dict) or isinstance(obj, list) or isinstance(obj, tuple):
            if id(obj) in marked and not is_hog_callable(obj) and not is_hog_closure(obj):
                return None
            else:
                marked.add(id(obj))
                try:
                    if isinstance(obj, dict):
                        if is_hog_callable(obj):
                            return f"fn<{obj['name']}({obj['argCount']})>"
                        if is_hog_closure(obj):
                            return f"fn<{obj['callable']['name']}({obj['callable']['argCount']})>"
                        return {json_safe(k): json_safe(v) for k, v in obj.items()}
                    elif isinstance(obj, list):
                        return [json_safe(v) for v in obj]
                    elif isinstance(obj, tuple):
                        return tuple(json_safe(v) for v in obj)
                finally:
                    marked.remove(id(obj))
        return obj

    indent = _normalize_json_indent(args)
    try:
        if indent is not None:
            return json.dumps(json_safe(args[0]), indent=indent)
        return json.dumps(json_safe(args[0]))
    except ValueError as e:
        raise HogVMException(str(e)) from e


def JSONHas(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    obj = args[0]
    path = args[1:]
    current = obj
    for key in path:
        currentParsed = current
        if isinstance(current, str):
            try:
                currentParsed = json.loads(current)
            except json.JSONDecodeError:
                return False
        if isinstance(currentParsed, dict):
            if key not in currentParsed:
                return False
            current = currentParsed[key]
        elif isinstance(currentParsed, list):
            if isinstance(key, int):
                if key < 0:
                    if key < -len(currentParsed):
                        return False
                    current = currentParsed[len(currentParsed) + key]
                elif key == 0:
                    return False
                else:
                    if key > len(currentParsed):
                        return False
                    current = currentParsed[key - 1]
            else:
                return False
        else:
            return False
    return True


def isValidJSON(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    try:
        json.loads(args[0])
        return True
    except json.JSONDecodeError:
        return False


def JSONLength(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> int:
    obj = args[0]
    path = args[1:]
    try:
        if isinstance(obj, str):
            obj = json.loads(obj)
    except json.JSONDecodeError:
        return 0
    if not isinstance(obj, dict) and not isinstance(obj, list):
        return 0
    current = get_nested_value(obj, path, nullish=True)
    if isinstance(current, dict) or isinstance(current, list):
        return len(current)
    return 0


def JSONExtractBool(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    obj = args[0]
    path = args[1:]
    try:
        if isinstance(obj, str):
            obj = json.loads(obj)
    except json.JSONDecodeError:
        return False
    if len(path) > 0:
        obj = get_nested_value(obj, path, nullish=True)
    if isinstance(obj, bool):
        return obj
    return False


def base64Encode(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str:
    import base64

    return base64.b64encode(args[0].encode()).decode()


def base64Decode(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str:
    import base64

    return base64.b64decode(args[0].encode()).decode()


def encodeURLComponent(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str:
    import urllib.parse

    return urllib.parse.quote(args[0], safe="")


def decodeURLComponent(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str:
    import urllib.parse

    return urllib.parse.unquote(args[0])


def tryDecodeURLComponent(
    args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float
) -> Optional[str]:
    import urllib.parse

    s = args[0]
    if not s:
        return s

    # JavaScript's decodeURIComponent throws on invalid percent-encoding
    # Python's unquote is lenient, so check for % not followed by 2 hex digits
    if re.search(r"%(?![0-9A-Fa-f]{2})", s):
        return None

    try:
        return urllib.parse.unquote(s)
    except Exception:
        return None


def trim(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str | None:
    if args[0] is None:
        return None
    char = str(args[1]) if len(args) > 1 and isinstance(args[1], str) else None
    if len(args) > 1:
        if char is None:
            char = " "
        if len(char) > 1:
            return ""
    return args[0].strip(char)


def trimLeft(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str | None:
    if args[0] is None:
        return None
    char = str(args[1]) if len(args) > 1 and isinstance(args[1], str) else None
    if len(args) > 1:
        if char is None:
            char = " "
        if len(char) > 1:
            return ""
    return args[0].lstrip(char)


def trimRight(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str | None:
    if args[0] is None:
        return None
    char = str(args[1]) if len(args) > 1 and isinstance(args[1], str) else None
    if len(args) > 1:
        if char is None:
            char = " "
        if len(char) > 1:
            return ""
    return args[0].rstrip(char)


def _split_bounded_string(string: str, separator: str | None, max_parts: int) -> list[str]:
    if separator == "":
        raise ValueError("empty separator")
    if max_parts == 0:
        return []
    if separator is None:
        result: list[str] = []
        for match_obj in re.finditer(r"\S+", string):
            result.append(match_obj.group(0))
            if len(result) == max_parts:
                break
        return result
    sep_len = len(separator)
    pos = 0
    result = []
    for _ in range(max_parts):
        idx = string.find(separator, pos)
        if idx == -1:
            result.append(string[pos:])
            break
        result.append(string[pos:idx])
        pos = idx + sep_len
    return result


def splitByString(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> list | None:
    separator = args[0]
    string = args[1]
    if string is None:
        return None
    max_parts = _normalize_split_limit(args)
    if max_parts is not None:
        if max_parts >= 0 and isinstance(string, str) and (separator is None or isinstance(separator, str)):
            return _split_bounded_string(string, separator, max_parts)
        parts = string.split(separator, max_parts)
        if len(parts) > max_parts:
            return parts[:max_parts]
        return parts
    if len(args) > 2 and args[2] is not None:
        parts = string.split(separator, args[2])
        if len(parts) > args[2]:
            return parts[: args[2]]
        return parts
    return string.split(separator)


def generateUUIDv4(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str:
    import uuid

    return str(uuid.uuid4())


def randomFloat(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> float:
    return random.random()


def keys(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> list:
    obj = args[0]
    if isinstance(obj, dict):
        return list(obj.keys())
    if isinstance(obj, list) or isinstance(obj, tuple):
        return list(range(len(obj)))
    return []


def values(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> list:
    obj = args[0]
    if isinstance(obj, dict):
        return list(obj.values())
    if isinstance(obj, list) or isinstance(obj, tuple):
        return list(obj)
    return []


def arrayPushBack(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> list:
    arr = args[0]
    item = args[1]
    if not isinstance(arr, list):
        return [item]
    return [*arr, item]


def arrayPushFront(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> list:
    arr = args[0]
    item = args[1]
    if not isinstance(arr, list):
        return [item]
    return [item, *arr]


def arrayPopBack(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> list:
    arr = args[0]
    if not isinstance(arr, list):
        return []
    return arr[:-1]


def arrayPopFront(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> list:
    arr = args[0]
    if not isinstance(arr, list):
        return []
    return arr[1:]


def arraySort(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> list:
    arr = args[0]
    if not isinstance(arr, list):
        return []
    return sorted(arr)


def arrayReverse(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> list:
    arr = args[0]
    if not isinstance(arr, list):
        return []
    return arr[::-1]


def arrayReverseSort(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> list:
    arr = args[0]
    if not isinstance(arr, list):
        return []
    return sorted(arr, reverse=True)


def arrayStringConcat(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str:
    arr = args[0]
    sep = args[1] if len(args) > 1 else ""
    if not isinstance(arr, list):
        return ""
    try:
        return sep.join([str(s) for s in arr])
    except ValueError as e:
        raise HogVMException(str(e)) from e


def has(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    if len(args) < 2 or not isinstance(args[0], list):
        return False
    return args[1] in args[0]


def _formatDateTime(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    if len(args) < 2:
        raise ValueError("formatDateTime requires at least 2 arguments")
    return formatDateTime(args[0], args[1], args[2] if len(args) > 2 else None)


def _typeof(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str:
    if args[0] is None:
        return "null"
    elif is_hog_datetime(args[0]):
        return "datetime"
    elif is_hog_date(args[0]):
        return "date"
    elif is_hog_error(args[0]):
        return "error"
    elif is_hog_callable(args[0]) or is_hog_closure(args[0]):
        return "function"
    elif isinstance(args[0], list):
        return "array"
    elif isinstance(args[0], tuple):
        return "tuple"
    elif isinstance(args[0], dict):
        return "object"
    elif args[0] is True or args[0] is False:
        return "boolean"
    elif isinstance(args[0], int):
        return "integer"
    elif isinstance(args[0], float):
        return "float"
    elif isinstance(args[0], str):
        return "string"
    return "unknown"


def apply_interval_to_datetime(dt: dict, interval: dict) -> dict:
    # interval["unit"] in {"day", "hour", "minute", "month"}
    if not (is_hog_date(dt) or is_hog_datetime(dt)):
        raise ValueError("Expected a HogDate or HogDateTime")

    zone = dt["zone"] if is_hog_datetime(dt) else "UTC"
    if is_hog_datetime(dt):
        base_dt = datetime.datetime.fromtimestamp(dt["dt"], datetime.UTC).replace(tzinfo=None)
        base_dt = pytz.timezone(zone).localize(base_dt)
    else:
        base_dt = datetime.datetime(dt["year"], dt["month"], dt["day"], tzinfo=pytz.timezone(zone))

    value = interval["value"]
    unit = interval["unit"]

    if unit == "day":
        base_dt = base_dt + datetime.timedelta(days=value)
    elif unit == "hour":
        base_dt = base_dt + datetime.timedelta(hours=value)
    elif unit == "minute":
        base_dt = base_dt + datetime.timedelta(minutes=value)
    elif unit == "second":
        base_dt = base_dt + datetime.timedelta(seconds=value)
    elif unit == "month":
        # Add months by incrementing month/year
        # Adding months can overflow year and month boundaries
        # We'll do a rough calculation
        year = base_dt.year
        month = base_dt.month + value
        day = base_dt.day
        # adjust year and month
        year += (month - 1) // 12
        month = ((month - 1) % 12) + 1
        # If day is invalid for the new month, clamp
        # For simplicity, clamp to last valid day of month
        # This matches ClickHouse dateAdd('month',...) behavior
        while True:
            try:
                base_dt = base_dt.replace(year=year, month=month, day=day)
                break
            except ValueError:
                day -= 1
        # no need to add timedelta here
    else:
        raise ValueError(f"Unknown interval unit {unit}")

    if is_hog_date(dt):
        return {
            "__hogDate__": True,
            "year": base_dt.year,
            "month": base_dt.month,
            "day": base_dt.day,
        }
    else:
        return {
            "__hogDateTime__": True,
            "dt": base_dt.timestamp(),
            "zone": zone,
        }


def date_add(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    # dateAdd(unit, amount, datetime)
    # unit: 'second','minute','hour','day','week','month','year'...
    unit = args[0]
    amount = args[1]
    dt = args[2]

    if unit in ["day", "hour", "minute", "second", "month"]:
        pass
    elif unit == "week":
        # dateAdd('week', x, ...) = dateAdd('day', x*7, ...)
        unit = "day"
        amount = checked_mul(amount, 7)
    elif unit == "year":
        # year intervals: adding year means 12 months
        unit = "month"
        amount = checked_mul(amount, 12)
    else:
        raise ValueError(f"Unsupported interval unit: {unit}")

    interval = to_hog_interval(amount, unit)
    return apply_interval_to_datetime(dt, interval)


def date_diff(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    # dateDiff(unit, start, end)
    unit = args[0]
    start = args[1]
    end = args[2]

    # Convert start/end to aware datetimes
    def to_dt(obj):
        if is_hog_datetime(obj):
            z = obj["zone"]
            return pytz.timezone(z).localize(
                datetime.datetime.fromtimestamp(obj["dt"], datetime.UTC).replace(tzinfo=None)
            )
        elif is_hog_date(obj):
            return pytz.UTC.localize(datetime.datetime(obj["year"], obj["month"], obj["day"]))
        else:
            # try parse string
            d = datetime.datetime.fromisoformat(obj)
            return d.replace(tzinfo=pytz.UTC)

    start_dt = to_dt(start)
    end_dt = to_dt(end)

    diff = end_dt - start_dt
    if unit == "day":
        return diff.days
    elif unit == "hour":
        return int(diff.total_seconds() // 3600)
    elif unit == "minute":
        return int(diff.total_seconds() // 60)
    elif unit == "second":
        return int(diff.total_seconds())
    elif unit == "week":
        return diff.days // 7
    elif unit == "month":
        # approximate: count months difference
        return (end_dt.year - start_dt.year) * 12 + (end_dt.month - start_dt.month)
    elif unit == "year":
        return end_dt.year - start_dt.year
    else:
        raise ValueError(f"Unsupported unit for dateDiff: {unit}")


def date_trunc(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    # dateTrunc(unit, datetime)
    unit = args[0]
    dt = args[1]

    if not is_hog_datetime(dt):
        raise ValueError("Expected a DateTime for dateTrunc")

    zone = dt["zone"]
    base_dt = datetime.datetime.fromtimestamp(dt["dt"], datetime.UTC).replace(tzinfo=None)
    base_dt = pytz.timezone(zone).localize(base_dt)

    if unit == "year":
        truncated = datetime.datetime(base_dt.year, 1, 1, tzinfo=base_dt.tzinfo)
    elif unit == "month":
        truncated = datetime.datetime(base_dt.year, base_dt.month, 1, tzinfo=base_dt.tzinfo)
    elif unit == "day":
        truncated = datetime.datetime(base_dt.year, base_dt.month, base_dt.day, tzinfo=base_dt.tzinfo)
    elif unit == "hour":
        truncated = datetime.datetime(base_dt.year, base_dt.month, base_dt.day, base_dt.hour, tzinfo=base_dt.tzinfo)
    elif unit == "minute":
        truncated = datetime.datetime(
            base_dt.year, base_dt.month, base_dt.day, base_dt.hour, base_dt.minute, tzinfo=base_dt.tzinfo
        )
    else:
        raise ValueError(f"Unsupported unit for dateTrunc: {unit}")

    return {
        "__hogDateTime__": True,
        "dt": truncated.timestamp(),
        "zone": zone,
    }


def coalesce(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    for a in args:
        if a is not None:
            return a
    return None


def assumeNotNull(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    if args[0] is None:
        raise ValueError("Value is null in assumeNotNull")
    return args[0]


def equals(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    return args[0] == args[1]


def greater(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    return args[0] is not None and args[1] is not None and args[0] > args[1]


def greaterOrEquals(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    return args[0] is not None and args[1] is not None and args[0] >= args[1]


def less(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    return args[0] is not None and args[1] is not None and args[0] < args[1]


def lessOrEquals(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    return args[0] is not None and args[1] is not None and args[0] <= args[1]


def notEquals(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    return args[0] != args[1]


def not_fn(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    return not bool(args[0])


def and_fn(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    return all(args)


def or_fn(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    return any(args)


def if_fn(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return args[1] if args[0] else args[2]


def in_fn(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    return args[0] in args[1] if isinstance(args[1], list | tuple) else False


def min2(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return args[0] if args[0] < args[1] else args[1]


def max2(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return args[0] if args[0] > args[1] else args[1]


def plus(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    if isinstance(args[0], str) and isinstance(args[1], str):
        return args[0] + args[1]
    return checked_add(args[0], args[1])


def minus(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return checked_sub(args[0], args[1])


def multiIf(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    # multiIf(cond1, val1, cond2, val2, ..., default)
    default = args[-1]
    pairs = args[:-1]
    for i in range(0, len(pairs), 2):
        cond = pairs[i]
        val = pairs[i + 1]
        if cond:
            return val
    return default


def floor_fn(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return math.floor(args[0])


def extract(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    # extract(part, datetime)
    # part in { 'year', 'month', 'day', 'hour', 'minute', 'second' }
    part = args[0]
    val = args[1]

    def to_dt(obj):
        if is_hog_datetime(obj):
            z = obj["zone"]
            return pytz.timezone(z).localize(
                datetime.datetime.fromtimestamp(obj["dt"], datetime.UTC).replace(tzinfo=None)
            )
        elif is_hog_date(obj):
            return pytz.UTC.localize(datetime.datetime(obj["year"], obj["month"], obj["day"]))
        else:
            d = datetime.datetime.fromisoformat(obj)
            return d.replace(tzinfo=pytz.UTC)

    dt = to_dt(val)
    if part == "year":
        return dt.year
    elif part == "month":
        return dt.month
    elif part == "day":
        return dt.day
    elif part == "hour":
        return dt.hour
    elif part == "minute":
        return dt.minute
    elif part == "second":
        return dt.second
    else:
        raise ValueError(f"Unknown extract part: {part}")


def round_fn(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return round(args[0])


def startsWith(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    return isinstance(args[0], str) and isinstance(args[1], str) and args[0].startswith(args[1])


def substring(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    # substring(str, start, length)
    # start is 1-based.
    s = args[0]
    start = args[1]
    if not isinstance(s, str):
        return ""
    start_idx = start - 1
    length = args[2] if len(args) > 2 else len(s) - start_idx
    if start_idx < 0 or length < 0:
        return ""
    end_idx = start_idx + length
    return s[start_idx:end_idx] if 0 <= start_idx < len(s) else ""


def addDays(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    interval = to_hog_interval(args[1], "day")
    return apply_interval_to_datetime(args[0], interval)


def toIntervalDay(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return to_hog_interval(args[0], "day")


def toIntervalHour(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return to_hog_interval(args[0], "hour")


def toIntervalMinute(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return to_hog_interval(args[0], "minute")


def toIntervalMonth(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return to_hog_interval(args[0], "month")


def toYear(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return extract(["year", args[0]], team, stdout, timeout)


def toMonth_fn(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return extract(["month", args[0]], team, stdout, timeout)


def trunc_to_unit(dt: dict, unit: str, team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> dict:
    # helper for toStartOfDay, etc.
    if not is_hog_datetime(dt):
        if is_hog_date(dt):
            dt = toDateTime(f"{dt['year']:04d}-{dt['month']:02d}-{dt['day']:02d}")
        else:
            raise ValueError("Expected a Date or DateTime")

    return date_trunc([unit, dt], team, stdout, timeout)


def toStartOfDay(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return trunc_to_unit(args[0], "day", team, stdout, timeout)


def toStartOfHour(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return trunc_to_unit(args[0], "hour", team, stdout, timeout)


def toStartOfMonth(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    return trunc_to_unit(args[0], "month", team, stdout, timeout)


def toStartOfWeek(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    dt = args[0]
    if not is_hog_datetime(dt):
        if is_hog_date(dt):
            dt = toDateTime(f"{dt['year']}-{dt['month']:02d}-{dt['day']:02d}")
        else:
            raise ValueError("Expected a Date or DateTime")
    base_dt = datetime.datetime.fromtimestamp(dt["dt"], datetime.UTC).replace(tzinfo=None)
    zone = dt["zone"]
    base_dt = pytz.timezone(zone).localize(base_dt)
    weekday = base_dt.isoweekday()  # Monday=1, Sunday=7
    start_of_week = base_dt - datetime.timedelta(days=weekday - 1)
    start_of_week = start_of_week.replace(hour=0, minute=0, second=0, microsecond=0)
    return {
        "__hogDateTime__": True,
        "dt": start_of_week.timestamp(),
        "zone": zone,
    }


def toYYYYMM(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    y = toYear([args[0]], team, stdout, timeout)
    m = toMonth_fn([args[0]], team, stdout, timeout)
    return y * 100 + m


def today(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    now_dt = datetime.datetime.now(tz=pytz.UTC)
    return {
        "__hogDate__": True,
        "year": now_dt.year,
        "month": now_dt.month,
        "day": now_dt.day,
    }


# The stack charges a value for memory when it is pushed, after it is built. Check the requested
# length up front so an oversized sequence is refused before it is built. The ceiling mirrors the
# stack's own accounting: a list of N elements costs (N + 1) * COST_PER_UNIT (one unit for the
# list itself), so the largest length the stack accepts is MAX_MEMORY // COST_PER_UNIT - 1.
_MAX_SEQUENCE_LENGTH = MAX_MEMORY // COST_PER_UNIT - 1


def _guard_sequence_length(length: int) -> None:
    if length > _MAX_SEQUENCE_LENGTH:
        raise HogVMMemoryExceededException(memory_limit=MAX_MEMORY, attempted_memory=(length + 1) * COST_PER_UNIT)


def _range_memory_cost(args: list[Any]) -> int:
    length = args[0] if len(args) == 1 else args[1] - args[0]
    return (max(0, length) + 1) * COST_PER_UNIT


_ESTIMATE_CHUNK_SIZE = 4096
_SIMPLE_IDENTIFIER_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")


def _normalize_json_indent(args: list[Any]) -> int | None:
    if len(args) > 1 and isinstance(args[1], int) and not isinstance(args[1], bool) and args[1] > 0:
        return min(args[1], MAX_JSON_INDENT)
    return None


def _normalize_split_limit(args: list[Any]) -> int | None:
    if len(args) > 2 and args[2] is not None and isinstance(args[2], int):
        return int(args[2])
    return None


def _utf8_byte_length(text: str) -> int:
    if text.isascii():
        return len(text)
    return sum(
        len(text[i : i + _ESTIMATE_CHUNK_SIZE].encode("utf-8", "surrogatepass"))
        for i in range(0, len(text), _ESTIMATE_CHUNK_SIZE)
    )


_ITER_DONE = object()
_LOG10_2_LO = 301029995663981195
_LOG10_2_HI = 301029995663981196
_LOG10_SCALE = 10**18
_POW10_EXACT_FALLBACK_CAP = 4300


@functools.lru_cache(maxsize=256)
def _pow10(exp: int) -> int:
    return 10**exp


def _int_decimal_length(value: int) -> int:
    if value == 0:
        return 1
    sign = 1 if value < 0 else 0
    abs_val = -value if value < 0 else value
    if abs_val < _LOG10_SCALE:
        return sign + len(str(abs_val))
    bits = abs_val.bit_length()
    lo = ((bits - 1) * _LOG10_2_LO) // _LOG10_SCALE + 1
    hi = (bits * _LOG10_2_HI) // _LOG10_SCALE + 1
    if lo == hi:
        return sign + lo
    max_digits = sys.get_int_max_str_digits()
    exact_cap = max_digits if max_digits > 0 else _POW10_EXACT_FALLBACK_CAP
    if hi - lo > 1 or lo > exact_cap:
        return sign + hi
    return sign + (hi if abs_val >= _pow10(lo) else lo)


def _escaped_single_quote_length(text: str) -> int:
    return 2 + len(text) + sum(text.count(ch) * (len(repl) - 1) for ch, repl in singlequote_escape_chars_map.items())


def _escaped_identifier_length(identifier: Any) -> int:
    if isinstance(identifier, int):
        return _int_decimal_length(identifier)
    if not isinstance(identifier, str):
        return 10
    if _SIMPLE_IDENTIFIER_RE.match(identifier):
        return len(identifier)
    return (
        2
        + len(identifier)
        + sum(identifier.count(ch) * (len(repl) - 1) for ch, repl in backquote_escape_chars_map.items())
    )


def _json_escaped_str_length(text: str) -> int:
    if len(text) <= _ESTIMATE_CHUNK_SIZE:
        return len(json.dumps(text))
    return 2 + sum(
        len(json.dumps(text[i : i + _ESTIMATE_CHUNK_SIZE])) - 2 for i in range(0, len(text), _ESTIMATE_CHUNK_SIZE)
    )


def _python_repr_str_length(text: str) -> int:
    if len(text) <= _ESTIMATE_CHUNK_SIZE:
        return len(repr(text))
    use_double = "'" in text and '"' not in text
    if use_double:
        return 2 + sum(
            len(repr("'\"" + text[i : i + _ESTIMATE_CHUNK_SIZE])) - 5 - text.count("'", i, i + _ESTIMATE_CHUNK_SIZE)
            for i in range(0, len(text), _ESTIMATE_CHUNK_SIZE)
        )
    return 2 + sum(
        len(repr("'\"" + text[i : i + _ESTIMATE_CHUNK_SIZE])) - 5 for i in range(0, len(text), _ESTIMATE_CHUNK_SIZE)
    )


def _estimate_hog_value_length(root: Any, marked: set[int]) -> int:
    total = 0
    stack: list[tuple[int | None, Iterator[Any]]] = [(None, iter((root,)))]
    while stack:
        frame_id, iterator = stack[-1]
        obj = next(iterator, _ITER_DONE)
        if obj is _ITER_DONE:
            stack.pop()
            if frame_id is not None:
                marked.remove(frame_id)
            continue
        if obj is None or obj is True:
            total += 4
        elif obj is False:
            total += 5
        elif isinstance(obj, str):
            total += _escaped_single_quote_length(obj)
        elif isinstance(obj, int):
            total += _int_decimal_length(obj)
        elif isinstance(obj, float):
            total += len(str(obj))
        elif isinstance(obj, list | dict | tuple):
            obj_id = id(obj)
            if obj_id in marked:
                total += 4
                continue
            if isinstance(obj, dict) and is_hog_datetime(obj):
                total += 16 + len(str(float(obj["dt"]))) + _escaped_single_quote_length(obj["zone"] or "UTC")
            elif isinstance(obj, dict) and is_hog_date(obj):
                total += 10 + sum(
                    _int_decimal_length(obj[k]) if isinstance(obj[k], int) else 4 for k in ("year", "month", "day")
                )
            elif isinstance(obj, dict) and is_hog_closure(obj):
                marked.add(obj_id)
                stack.append((obj_id, iter((obj["callable"],))))
            elif isinstance(obj, dict) and is_hog_callable(obj):
                name = obj.get("name", "lambda")
                total += 6 + _escaped_identifier_length(name)
                marked.add(obj_id)
                stack.append((obj_id, iter((obj["argCount"],))))
            elif isinstance(obj, dict) and is_hog_error(obj):
                total += len(str(obj["type"])) + 2
                children: tuple[Any, ...]
                if obj.get("payload") is not None:
                    total += 2
                    children = (obj["message"], obj["payload"])
                else:
                    children = (obj["message"],)
                marked.add(obj_id)
                stack.append((obj_id, iter(children)))
            elif isinstance(obj, tuple):
                count = len(obj)
                prefix = 7 if count < 2 else 2
                if count == 0:
                    total += prefix
                    continue
                total += prefix + 2 * (count - 1)
                marked.add(obj_id)
                stack.append((obj_id, iter(obj)))
            elif isinstance(obj, list):
                count = len(obj)
                if count == 0:
                    total += 2
                    continue
                total += 2 + 2 * (count - 1)
                marked.add(obj_id)
                stack.append((obj_id, iter(obj)))
            else:
                count = len(obj)
                if count == 0:
                    total += 2
                    continue
                total += 2 + 2 * count + 2 * (count - 1)
                marked.add(obj_id)
                stack.append((obj_id, itertools.chain.from_iterable(obj.items())))
        else:
            total += len(str(obj))
    return total


def _estimate_python_str_length(root: Any, marked: set[int], nested: bool = False) -> int:
    total = 0
    stack: list[tuple[int | None, bool, Iterator[Any]]] = [(None, nested, iter((root,)))]
    while stack:
        frame_id, is_nested, iterator = stack[-1]
        obj = next(iterator, _ITER_DONE)
        if obj is _ITER_DONE:
            stack.pop()
            if frame_id is not None:
                marked.remove(frame_id)
            continue
        if obj is None or obj is True:
            total += 4
        elif obj is False:
            total += 5
        elif isinstance(obj, str):
            total += _python_repr_str_length(obj) if is_nested else len(obj)
        elif isinstance(obj, int):
            total += _int_decimal_length(obj)
        elif isinstance(obj, float):
            total += len(str(obj))
        elif isinstance(obj, list | dict | tuple):
            obj_id = id(obj)
            if obj_id in marked:
                total += 5
                continue
            count = len(obj)
            if count == 0:
                total += 2
                continue
            marked.add(obj_id)
            if isinstance(obj, dict):
                total += 2 + 2 * count + 2 * (count - 1)
                stack.append((obj_id, True, itertools.chain.from_iterable(obj.items())))
            else:
                total += 2 + 2 * (count - 1) + (1 if isinstance(obj, tuple) and count == 1 else 0)
                stack.append((obj_id, True, iter(obj)))
        else:
            total += len(str(obj))
    return total


def _estimate_json_key_length(key: Any) -> int:
    if isinstance(key, str):
        return _json_escaped_str_length(key)
    if key is None or key is True:
        return 6
    if key is False:
        return 7
    if isinstance(key, int):
        return 2 + _int_decimal_length(key)
    if isinstance(key, float):
        return 2 + _estimate_json_float_length(key)
    return 6


def _estimate_json_float_length(value: float) -> int:
    if math.isnan(value):
        return 3
    if math.isinf(value):
        return 9 if value < 0 else 8
    return len(str(value))


def _estimate_json_length(root: Any, indent: int | None, start_depth: int, marked: set[int]) -> int:
    total = 0
    stack: list[tuple[int | None, int, bool, Iterator[Any]]] = [(None, start_depth, False, iter((root,)))]
    while stack:
        frame_id, depth, is_dict_iter, iterator = stack[-1]
        entry: Any = next(iterator, _ITER_DONE)
        if entry is _ITER_DONE:
            stack.pop()
            if frame_id is not None:
                marked.remove(frame_id)
            continue
        if is_dict_iter:
            key, obj = entry
            total += _estimate_json_key_length(key) + 2
        else:
            obj = entry
        if obj is None or obj is True:
            total += 4
        elif obj is False:
            total += 5
        elif isinstance(obj, str):
            total += _json_escaped_str_length(obj)
        elif isinstance(obj, int):
            total += _int_decimal_length(obj)
        elif isinstance(obj, float):
            total += _estimate_json_float_length(obj)
        elif isinstance(obj, dict | list | tuple):
            obj_id = id(obj)
            if obj_id in marked:
                total += 4
                continue
            if isinstance(obj, dict) and is_hog_callable(obj):
                total += _json_escaped_str_length(f"fn<{obj['name']}({obj['argCount']})>")
                continue
            if isinstance(obj, dict) and is_hog_closure(obj):
                total += _json_escaped_str_length(f"fn<{obj['callable']['name']}({obj['callable']['argCount']})>")
                continue
            count = len(obj)
            if count == 0:
                total += 2
                continue
            if indent is not None:
                child_pad = 1 + (depth + 1) * indent
                close_pad = 1 + depth * indent
                total += 2 + child_pad + (count - 1) * (1 + child_pad) + close_pad
            else:
                total += 2 + (count - 1) * 2
            marked.add(obj_id)
            if isinstance(obj, dict):
                stack.append((obj_id, depth + 1, True, iter(obj.items())))
            else:
                stack.append((obj_id, depth + 1, False, iter(obj)))
    return total


def _json_stringify_memory_cost(args: list[Any]) -> int:
    indent = _normalize_json_indent(args)
    return COST_PER_UNIT + _estimate_json_length(args[0], indent, 0, set())


def _concat_fn(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str:
    try:
        return "".join([print_hog_string_output(arg) if arg is not None else "" for arg in args])
    except ValueError as e:
        raise HogVMException(str(e)) from e


def _concat_memory_cost(args: list[Any]) -> int:
    total = COST_PER_UNIT
    for arg in args:
        if arg is None:
            continue
        if isinstance(arg, str):
            total += len(arg)
        else:
            total += _estimate_hog_value_length(arg, set())
    return total


def _plus_memory_cost(args: list[Any]) -> int:
    if isinstance(args[0], str) and isinstance(args[1], str):
        return COST_PER_UNIT + len(args[0]) + len(args[1])
    return 0


def _replace_one_memory_cost(args: list[Any]) -> int:
    subject, search, replacement = args
    if not (isinstance(subject, str) and isinstance(search, str) and isinstance(replacement, str)):
        return 0
    delta = len(replacement) - len(search) if search in subject else 0
    return COST_PER_UNIT + max(0, len(subject) + delta)


def _replace_all_memory_cost(args: list[Any]) -> int:
    subject, search, replacement = args
    if not (isinstance(subject, str) and isinstance(search, str) and isinstance(replacement, str)):
        return 0
    return COST_PER_UNIT + max(0, len(subject) + subject.count(search) * (len(replacement) - len(search)))


def _array_string_concat_memory_cost(args: list[Any]) -> int:
    items = args[0]
    separator = args[1] if len(args) > 1 else ""
    if not (isinstance(items, list) and isinstance(separator, str)):
        return 0
    return (
        COST_PER_UNIT
        + len(separator) * max(0, len(items) - 1)
        + sum(_estimate_python_str_length(item, set()) for item in items)
    )


def _whitespace_split_cost(string: str, max_parts: int | None) -> int:
    bounded = max_parts is not None and max_parts >= 0
    if bounded and max_parts == 0:
        return COST_PER_UNIT
    parts = 0
    chars = 0
    prev_ended_non_ws = False
    for i in range(0, len(string), _ESTIMATE_CHUNK_SIZE):
        if bounded and max_parts is not None and parts == max_parts and not prev_ended_non_ws:
            return COST_PER_UNIT + parts * COST_PER_UNIT + chars
        chunk = string[i : i + _ESTIMATE_CHUNK_SIZE]
        tokens = chunk.split()
        if not tokens:
            prev_ended_non_ws = False
            continue
        continues = prev_ended_non_ws and not chunk[0].isspace()
        added = len(tokens) - (1 if continues else 0)
        if bounded and max_parts is not None and parts + added > max_parts:
            first = True
            for match_obj in re.finditer(r"\S+", chunk):
                if first and continues:
                    first = False
                    chars += match_obj.end() - match_obj.start()
                    continue
                first = False
                if parts == max_parts:
                    return COST_PER_UNIT + parts * COST_PER_UNIT + chars
                parts += 1
                chars += match_obj.end() - match_obj.start()
            return COST_PER_UNIT + parts * COST_PER_UNIT + chars
        parts += added
        chars += sum(map(len, tokens))
        prev_ended_non_ws = not chunk[-1].isspace()
    return COST_PER_UNIT + parts * COST_PER_UNIT + chars


def _split_by_string_memory_cost(args: list[Any]) -> int:
    separator = args[0]
    string = args[1]
    if not isinstance(string, str):
        return 0
    max_parts = _normalize_split_limit(args)
    if separator is None:
        return _whitespace_split_cost(string, max_parts)
    if not isinstance(separator, str) or separator == "":
        return 0
    if max_parts is not None and max_parts >= 0:
        if max_parts == 0:
            return COST_PER_UNIT
        if max_parts > len(string):
            count = string.count(separator)
            return COST_PER_UNIT + (count + 1) * COST_PER_UNIT + max(0, len(string) - count * len(separator))
        sep_len = len(separator)
        pos = 0
        parts = 0
        chars = 0
        for _ in range(max_parts):
            idx = string.find(separator, pos)
            parts += 1
            if idx == -1:
                chars += len(string) - pos
                break
            chars += idx - pos
            if COST_PER_UNIT + parts * COST_PER_UNIT + chars > MAX_MEMORY:
                return MAX_MEMORY + 1
            pos = idx + sep_len
        return COST_PER_UNIT + parts * COST_PER_UNIT + chars
    count = string.count(separator)
    parts = count + 1
    removed = count * len(separator)
    return COST_PER_UNIT + parts * COST_PER_UNIT + max(0, len(string) - removed)


def _base64_encode_memory_cost(args: list[Any]) -> int:
    if not isinstance(args[0], str):
        return 0
    return COST_PER_UNIT + ((_utf8_byte_length(args[0]) + 2) // 3) * 4


def range_fn(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    # range(a,b) -> [a..b-1], range(x) -> [0..x-1]
    if len(args) == 1:
        _guard_sequence_length(args[0])
        return list(range(args[0]))
    elif len(args) == 2:
        _guard_sequence_length(args[1] - args[0])
        return list(range(args[0], args[1]))
    else:
        raise ValueError("range function supports 1 or 2 arguments only")


def JSONExtractGeneric(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    if len(args) < 2:
        return None
    obj = args[0]
    try:
        if isinstance(obj, str):
            obj = json.loads(obj)
    except json.JSONDecodeError:
        return None
    # Last argument is the return type (ClickHouse convention), which we ignore.
    # Arguments between first and last are path components.
    path = args[1:-1] if len(args) > 2 else []
    val = get_nested_value(obj, path, True)
    return val


def JSONExtractArrayRaw(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    obj = args[0]
    path = args[1:]
    try:
        if isinstance(obj, str):
            obj = json.loads(obj)
    except json.JSONDecodeError:
        return None
    val = get_nested_value(obj, path, True)
    if isinstance(val, list):
        return val
    return None


def JSONExtractFloat(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    obj = args[0]
    path = args[1:]
    try:
        if isinstance(obj, str):
            obj = json.loads(obj)
    except json.JSONDecodeError:
        return None
    val = get_nested_value(obj, path, True)
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def JSONExtractInt(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    obj = args[0]
    path = args[1:]
    try:
        if isinstance(obj, str):
            obj = json.loads(obj)
    except json.JSONDecodeError:
        return None
    val = get_nested_value(obj, path, True)
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def JSONExtractString(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> Any:
    obj = args[0]
    path = args[1:]
    try:
        if isinstance(obj, str):
            obj = json.loads(obj)
    except json.JSONDecodeError:
        return None
    val = get_nested_value(obj, path, True)
    return str(val) if val is not None else None


def multiSearchAnyCaseInsensitive(args: list[Any], team, stdout, timeout):
    if args[0] is None or args[1] is None:
        return 0
    haystack = str(args[0]).lower()
    needles = args[1] if isinstance(args[1], list) else []
    return int(any(str(needle).lower() in haystack for needle in needles))


def extractRegex(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> str:
    return regex_extract(args[0], args[1])


def match(args: list[Any], team: Optional["Team"], stdout: Optional[list[str]], timeout: float) -> bool:
    if args[0] is None or args[1] is None:
        return False
    input_string = _require_string(args[0], "input", "match")
    pattern = _require_string(args[1], "pattern", "match")
    _validate_regex_pattern(pattern)
    return _compile_regex(pattern).search(input_string) is not None


STL: dict[str, STLFunction] = {
    "concat": STLFunction(
        fn=_concat_fn,
        minArgs=1,
        maxArgs=None,
        memory_cost=_concat_memory_cost,
    ),
    "match": STLFunction(fn=match, minArgs=2, maxArgs=2),
    "extractRegex": STLFunction(fn=extractRegex, minArgs=2, maxArgs=2),
    "like": STLFunction(fn=lambda args, team, stdout, timeout: like(args[0], args[1]), minArgs=2, maxArgs=2),
    "ilike": STLFunction(fn=lambda args, team, stdout, timeout: like(args[0], args[1], True), minArgs=2, maxArgs=2),
    "notLike": STLFunction(fn=lambda args, team, stdout, timeout: not like(args[0], args[1]), minArgs=2, maxArgs=2),
    "notILike": STLFunction(
        fn=lambda args, team, stdout, timeout: not like(args[0], args[1], True), minArgs=2, maxArgs=2
    ),
    "toString": STLFunction(fn=toString, minArgs=1, maxArgs=2),
    "toUUID": STLFunction(fn=toString, minArgs=1, maxArgs=1),
    "toInt": STLFunction(fn=toInt, minArgs=1, maxArgs=1),
    "toFloat": STLFunction(fn=toFloat, minArgs=1, maxArgs=1),
    "ifNull": STLFunction(fn=ifNull, minArgs=2, maxArgs=2),
    "isNull": STLFunction(fn=lambda args, team, stdout, timeout: args[0] is None, minArgs=1, maxArgs=1),
    "isNotNull": STLFunction(fn=lambda args, team, stdout, timeout: args[0] is not None, minArgs=1, maxArgs=1),
    "length": STLFunction(fn=length, minArgs=1, maxArgs=1),
    "empty": STLFunction(fn=empty, minArgs=1, maxArgs=1),
    "notEmpty": STLFunction(
        fn=lambda args, team, stdout, timeout: not empty(args, team, stdout, timeout), minArgs=1, maxArgs=1
    ),
    "tuple": STLFunction(fn=lambda args, team, stdout, timeout: tuple(args), minArgs=0, maxArgs=None),
    "lower": STLFunction(
        fn=lambda args, team, stdout, timeout: args[0].lower() if args[0] is not None else None, minArgs=1, maxArgs=1
    ),
    "upper": STLFunction(
        fn=lambda args, team, stdout, timeout: args[0].upper() if args[0] is not None else None, minArgs=1, maxArgs=1
    ),
    "reverse": STLFunction(
        fn=lambda args, team, stdout, timeout: args[0][::-1] if args[0] is not None else None, minArgs=1, maxArgs=1
    ),
    "print": STLFunction(fn=print, minArgs=0, maxArgs=None),
    "jsonParse": STLFunction(fn=jsonParse, minArgs=1, maxArgs=1),
    "jsonStringify": STLFunction(fn=jsonStringify, minArgs=1, maxArgs=2, memory_cost=_json_stringify_memory_cost),
    "JSONHas": STLFunction(fn=JSONHas, minArgs=1, maxArgs=None),
    "isValidJSON": STLFunction(fn=isValidJSON, minArgs=1, maxArgs=1),
    "JSONLength": STLFunction(fn=JSONLength, minArgs=1, maxArgs=None),
    "JSONExtractBool": STLFunction(fn=JSONExtractBool, minArgs=1, maxArgs=None),
    "base64Encode": STLFunction(fn=base64Encode, minArgs=1, maxArgs=1, memory_cost=_base64_encode_memory_cost),
    "base64Decode": STLFunction(fn=base64Decode, minArgs=1, maxArgs=1),
    "encodeURLComponent": STLFunction(fn=encodeURLComponent, minArgs=1, maxArgs=1),
    "decodeURLComponent": STLFunction(fn=decodeURLComponent, minArgs=1, maxArgs=1),
    "tryDecodeURLComponent": STLFunction(fn=tryDecodeURLComponent, minArgs=1, maxArgs=1),
    "replaceOne": STLFunction(
        fn=lambda args, team, stdout, timeout: args[0].replace(args[1], args[2], 1) if args[0] is not None else None,
        minArgs=3,
        maxArgs=3,
        memory_cost=_replace_one_memory_cost,
    ),
    "replaceAll": STLFunction(
        fn=lambda args, team, stdout, timeout: args[0].replace(args[1], args[2]) if args[0] is not None else None,
        minArgs=3,
        maxArgs=3,
        memory_cost=_replace_all_memory_cost,
    ),
    "position": STLFunction(
        fn=lambda args, team, stdout, timeout: (
            (args[0].index(str(args[1])) + 1) if isinstance(args[0], str) and str(args[1]) in args[0] else 0
        ),
        minArgs=2,
        maxArgs=3,
    ),
    "positionCaseInsensitive": STLFunction(
        fn=lambda args, team, stdout, timeout: (
            (args[0].lower().index(str(args[1]).lower()) + 1)
            if isinstance(args[0], str) and str(args[1]).lower() in args[0].lower()
            else 0
        ),
        minArgs=2,
        maxArgs=3,
    ),
    "trim": STLFunction(fn=trim, minArgs=1, maxArgs=2),
    "trimLeft": STLFunction(fn=trimLeft, minArgs=1, maxArgs=2),
    "trimRight": STLFunction(fn=trimRight, minArgs=1, maxArgs=2),
    "splitByString": STLFunction(fn=splitByString, minArgs=2, maxArgs=3, memory_cost=_split_by_string_memory_cost),
    "generateUUIDv4": STLFunction(fn=generateUUIDv4, minArgs=0, maxArgs=0),
    "randomFloat": STLFunction(fn=randomFloat, minArgs=0, maxArgs=0),
    "sha256Hex": STLFunction(fn=lambda args, team, stdout, timeout: sha256(args[0]), minArgs=1, maxArgs=1),
    "sha256": STLFunction(
        fn=lambda args, team, stdout, timeout: sha256(args[0], args[1] if len(args) > 1 else "hex"),
        minArgs=1,
        maxArgs=2,
    ),
    "sha1Hex": STLFunction(fn=lambda args, team, stdout, timeout: sha1(args[0]), minArgs=1, maxArgs=1),
    "sha1": STLFunction(
        fn=lambda args, team, stdout, timeout: sha1(args[0], args[1] if len(args) > 1 else "hex"),
        minArgs=1,
        maxArgs=2,
    ),
    "md5Hex": STLFunction(fn=lambda args, team, stdout, timeout: md5(args[0]), minArgs=1, maxArgs=1),
    "md5": STLFunction(
        fn=lambda args, team, stdout, timeout: md5(args[0], args[1] if len(args) > 1 else "hex"), minArgs=1, maxArgs=2
    ),
    "sha1HmacChainHex": STLFunction(
        fn=lambda args, team, stdout, timeout: sha1HmacChain(args[0], "hex"),
        minArgs=1,
        maxArgs=1,
    ),
    "sha1HmacChain": STLFunction(
        fn=lambda args, team, stdout, timeout: sha1HmacChain(args[0], args[1] if len(args) > 1 else "hex"),
        minArgs=1,
        maxArgs=2,
    ),
    "sha256HmacChainHex": STLFunction(
        fn=lambda args, team, stdout, timeout: sha256HmacChain(args[0], "hex"),
        minArgs=1,
        maxArgs=1,
    ),
    "sha256HmacChain": STLFunction(
        fn=lambda args, team, stdout, timeout: sha256HmacChain(args[0], args[1] if len(args) > 1 else "hex"),
        minArgs=1,
        maxArgs=2,
    ),
    "sha256HmacBase64Key": STLFunction(
        fn=lambda args, team, stdout, timeout: sha256HmacBase64Key(
            args[0], args[1], args[2] if len(args) > 2 and args[2] is not None else "hex"
        ),
        minArgs=2,
        maxArgs=3,
    ),
    "ed25519Verify": STLFunction(
        fn=lambda args, team, stdout, timeout: ed25519Verify(
            args[0], args[1], args[2], args[3] if len(args) > 3 and args[3] is not None else "hex"
        ),
        minArgs=3,
        maxArgs=4,
    ),
    "isIPAddressInRange": STLFunction(
        fn=lambda args, team, stdout, timeout: isIPAddressInRange(args[0], args[1]), minArgs=2, maxArgs=2
    ),
    "keys": STLFunction(fn=keys, minArgs=1, maxArgs=1),
    "values": STLFunction(fn=values, minArgs=1, maxArgs=1),
    "indexOf": STLFunction(
        fn=lambda args, team, stdout, timeout: (
            (args[0].index(args[1]) + 1) if isinstance(args[0], list) and args[1] in args[0] else 0
        ),
        minArgs=2,
        maxArgs=2,
    ),
    "arrayPushBack": STLFunction(fn=arrayPushBack, minArgs=2, maxArgs=2),
    "arrayPushFront": STLFunction(fn=arrayPushFront, minArgs=2, maxArgs=2),
    "arrayPopBack": STLFunction(fn=arrayPopBack, minArgs=1, maxArgs=1),
    "arrayPopFront": STLFunction(fn=arrayPopFront, minArgs=1, maxArgs=1),
    "arraySort": STLFunction(fn=arraySort, minArgs=1, maxArgs=None),
    "arrayReverse": STLFunction(fn=arrayReverse, minArgs=1, maxArgs=1),
    "arrayReverseSort": STLFunction(fn=arrayReverseSort, minArgs=1, maxArgs=None),
    "arrayStringConcat": STLFunction(
        fn=arrayStringConcat, minArgs=1, maxArgs=2, memory_cost=_array_string_concat_memory_cost
    ),
    "has": STLFunction(fn=has, minArgs=2, maxArgs=2),
    "now": STLFunction(fn=lambda args, team, stdout, timeout: now(), minArgs=0, maxArgs=1),
    "toUnixTimestamp": STLFunction(
        fn=lambda args, team, stdout, timeout: toUnixTimestamp(args[0], args[1] if len(args) > 1 else None),
        minArgs=1,
        maxArgs=2,
    ),
    "fromUnixTimestamp": STLFunction(
        fn=lambda args, team, stdout, timeout: fromUnixTimestamp(args[0]), minArgs=1, maxArgs=1
    ),
    "toUnixTimestampMilli": STLFunction(
        fn=lambda args, team, stdout, timeout: toUnixTimestampMilli(args[0]), minArgs=1, maxArgs=2
    ),
    "fromUnixTimestampMilli": STLFunction(
        fn=lambda args, team, stdout, timeout: fromUnixTimestampMilli(args[0]), minArgs=1, maxArgs=1
    ),
    "toTimeZone": STLFunction(
        fn=lambda args, team, stdout, timeout: toTimeZone(args[0], args[1]), minArgs=2, maxArgs=2
    ),
    "toDate": STLFunction(fn=lambda args, team, stdout, timeout: toDate(args[0]), minArgs=1, maxArgs=1),
    "toDateTime": STLFunction(fn=lambda args, team, stdout, timeout: toDateTime(args[0]), minArgs=1, maxArgs=2),
    "formatDateTime": STLFunction(fn=_formatDateTime, minArgs=2, maxArgs=3),
    "HogError": STLFunction(
        fn=lambda args, team, stdout, timeout: new_hog_error(
            args[0], args[1] if len(args) > 1 else None, args[2] if len(args) > 2 else None
        ),
        minArgs=1,
        maxArgs=3,
    ),
    "Error": STLFunction(
        fn=lambda args, team, stdout, timeout: new_hog_error(
            "Error", args[0] if len(args) > 0 else None, args[1] if len(args) > 1 else None
        ),
        minArgs=0,
        maxArgs=2,
    ),
    "RetryError": STLFunction(
        fn=lambda args, team, stdout, timeout: new_hog_error(
            "RetryError", args[0] if len(args) > 0 else None, args[1] if len(args) > 1 else None
        ),
        minArgs=0,
        maxArgs=2,
    ),
    "NotImplementedError": STLFunction(
        fn=lambda args, team, stdout, timeout: new_hog_error(
            "NotImplementedError", args[0] if len(args) > 0 else None, args[1] if len(args) > 1 else None
        ),
        minArgs=0,
        maxArgs=2,
    ),
    "typeof": STLFunction(fn=_typeof, minArgs=1, maxArgs=1),
    "JSONExtract": STLFunction(fn=JSONExtractGeneric, minArgs=2),
    "JSONExtractArrayRaw": STLFunction(fn=JSONExtractArrayRaw, minArgs=1),
    "JSONExtractFloat": STLFunction(fn=JSONExtractFloat, minArgs=1),
    "JSONExtractInt": STLFunction(fn=JSONExtractInt, minArgs=1),
    "JSONExtractString": STLFunction(fn=JSONExtractString, minArgs=1),
    "and": STLFunction(fn=and_fn, minArgs=1, maxArgs=None),
    "addDays": STLFunction(fn=addDays, minArgs=2, maxArgs=2),
    "assumeNotNull": STLFunction(fn=assumeNotNull, minArgs=1, maxArgs=1),
    "coalesce": STLFunction(fn=coalesce, minArgs=1, maxArgs=None),
    "dateAdd": STLFunction(fn=date_add, minArgs=3, maxArgs=3),
    "dateDiff": STLFunction(fn=date_diff, minArgs=3, maxArgs=3),
    "dateTrunc": STLFunction(fn=date_trunc, minArgs=2, maxArgs=3),
    "equals": STLFunction(fn=equals, minArgs=2, maxArgs=2),
    "extract": STLFunction(fn=extract, minArgs=2, maxArgs=2),
    "floor": STLFunction(fn=floor_fn, minArgs=1, maxArgs=2),
    "greater": STLFunction(fn=greater, minArgs=2, maxArgs=2),
    "greaterOrEquals": STLFunction(fn=greaterOrEquals, minArgs=2, maxArgs=2),
    "if": STLFunction(fn=if_fn, minArgs=3, maxArgs=3),
    "in": STLFunction(fn=in_fn, minArgs=2, maxArgs=2),
    "less": STLFunction(fn=less, minArgs=2, maxArgs=2),
    "lessOrEquals": STLFunction(fn=lessOrEquals, minArgs=2, maxArgs=2),
    "min2": STLFunction(fn=min2, minArgs=2, maxArgs=2),
    "max2": STLFunction(fn=max2, minArgs=2, maxArgs=2),
    "minus": STLFunction(fn=minus, minArgs=2, maxArgs=2),
    "multiIf": STLFunction(fn=multiIf, minArgs=3),
    "not": STLFunction(fn=not_fn, minArgs=1, maxArgs=1),
    "notEquals": STLFunction(fn=notEquals, minArgs=2, maxArgs=2),
    "or": STLFunction(fn=or_fn, minArgs=1, maxArgs=None),
    "plus": STLFunction(fn=plus, minArgs=2, maxArgs=2, memory_cost=_plus_memory_cost),
    "range": STLFunction(fn=range_fn, minArgs=1, maxArgs=2, memory_cost=_range_memory_cost),
    "round": STLFunction(fn=round_fn, minArgs=1, maxArgs=2),
    "startsWith": STLFunction(fn=startsWith, minArgs=2, maxArgs=2),
    "substring": STLFunction(fn=substring, minArgs=2, maxArgs=3),
    "toIntervalDay": STLFunction(fn=toIntervalDay, minArgs=1, maxArgs=1),
    "toIntervalHour": STLFunction(fn=toIntervalHour, minArgs=1, maxArgs=1),
    "toIntervalMinute": STLFunction(fn=toIntervalMinute, minArgs=1, maxArgs=1),
    "toIntervalMonth": STLFunction(fn=toIntervalMonth, minArgs=1, maxArgs=1),
    "toMonth": STLFunction(fn=toMonth_fn, minArgs=1, maxArgs=1),
    "toStartOfDay": STLFunction(fn=toStartOfDay, minArgs=1, maxArgs=2),
    "toStartOfHour": STLFunction(fn=toStartOfHour, minArgs=1, maxArgs=1),
    "toStartOfMonth": STLFunction(fn=toStartOfMonth, minArgs=1, maxArgs=1),
    "toStartOfWeek": STLFunction(fn=toStartOfWeek, minArgs=1, maxArgs=2),
    "toYYYYMM": STLFunction(fn=toYYYYMM, minArgs=1, maxArgs=1),
    "toYear": STLFunction(fn=toYear, minArgs=1, maxArgs=1),
    "today": STLFunction(fn=today, minArgs=0, maxArgs=0),
    # only in python, async function in nodejs
    "sleep": STLFunction(fn=sleep, minArgs=1, maxArgs=1, is_blocking=True),
    "run": STLFunction(fn=run, minArgs=1, maxArgs=1, is_blocking=True),
    "multiSearchAnyCaseInsensitive": STLFunction(
        fn=multiSearchAnyCaseInsensitive,
        minArgs=2,
        maxArgs=2,
    ),
}

BLOCKING_FUNCTIONS: frozenset[str] = frozenset(name for name, spec in STL.items() if spec.is_blocking)
