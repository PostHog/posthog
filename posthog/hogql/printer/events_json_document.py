"""The SQL that rebuilds the document an SDK sent from the columns of one events_json row.

The cleaner splits event properties at insert: each `$feature/<key>` value goes into the typed `$feature_flags` map,
`$active_feature_flags` is dropped, and the keys `is_temporary_event_property` names go into `temporary_properties`,
which ClickHouse clears 60 days after insertion. A whole-document read puts those parts back so the document matches
the legacy table while the parts exist. The cleaner also stores every object and array as a string of its JSON text,
and the builder puts each one back as the object or array. The JSON type cannot store `null`, so the cleaner drops
every top-level null field and records its key in the column's null-key array. The HogQL printer and the batch export
source do not pass those arrays, so a property sent as `null` has no member in the documents they rebuild. They share
this builder so each of them returns the same document. The cohort seeder passes the arrays, so the document it
evaluates holds the same top-level members as the legacy table's text.
"""

import re
from collections.abc import Callable, Iterable, Sequence

from posthog.hogql.constants import (
    FEATURE_FLAG_PROPERTY_PREFIX,
    FEATURE_FLAG_VARIANT_SENTINELS,
    INACTIVE_FEATURE_FLAG_VALUES,
)
from posthog.hogql.escape_sql import escape_clickhouse_string

from posthog.clickhouse.events_json import EVENTS_PROPERTIES_JSON_SUBCOLUMNS, PERSON_PROPERTIES_JSON_SUBCOLUMNS

_FEATURE_FLAGS_KEY = "$feature_flags"

# `%2E`, the stored form of the dot in a dotted key. The percent sign is `\x25` because the driver would read a bare one
# as the start of a query parameter.
_ENCODED_DOT_SQL = r"'\x252E'"

_JSON_ESCAPED = r'"\\\x00-\x1f\u2028\u2029'
_MEMBER_EDGE = rf"[^%_{{}}\[\]:,{_JSON_ESCAPED}]"
_ONE_MEMBER_PATTERN = re.compile(
    rf"%(?={_MEMBER_EDGE})(?:[^%_{_JSON_ESCAPED}]|(?<={_MEMBER_EDGE})_(?={_MEMBER_EDGE}))+(?<={_MEMBER_EDGE})%"
)


def matches_within_one_member(like_pattern: str) -> bool:
    """Whether a LIKE pattern can match document text only inside one name or one value.

    A match that spans members needs a quote, or a separator at an edge of the pattern, as in `%:5%` or `%5,%`. A `_`
    can stand for one of those characters, so it needs an ordinary character on each side. The document text also
    escapes the characters of `_JSON_ESCAPED`, so a pattern that has one of them needs that text.
    """
    return _ONE_MEMBER_PATTERN.fullmatch(like_pattern) is not None


def wildcard_needs_json_text(like_pattern: str) -> bool:
    """Whether a pattern must be tested against the JSON text of each name and value.

    A `_` stands for one character, and the document text writes each character of `_JSON_ESCAPED` as two or more.
    """
    return "_" in like_pattern


def declared_string_paths(subcolumns: dict[str, str]) -> tuple[str, ...]:
    """The declared paths of a JSON column whose type is a plain or LowCardinality string."""
    return tuple(
        sorted(
            path for path, declared_type in subcolumns.items() if declared_type in ("String", "LowCardinality(String)")
        )
    )


EVENTS_PROPERTIES_DECLARED_STRING_PATHS = declared_string_paths(EVENTS_PROPERTIES_JSON_SUBCOLUMNS)
PERSON_PROPERTIES_DECLARED_STRING_PATHS = declared_string_paths(PERSON_PROPERTIES_JSON_SUBCOLUMNS)


def is_container_string_member_sql(raw_sql: str) -> str:
    """Whether a member's raw JSON is a string that holds a JSON object or array.

    `raw_sql` is a value as `JSONExtractKeysAndValuesRaw` returns it. The quoted prefix is tested first, so only a
    string that starts like a container is unquoted and parsed.
    """
    starts_like_container = f"(startsWith({raw_sql}, '\"[') or startsWith({raw_sql}, '\"{{'))"
    return f"{starts_like_container} and isValidJSON(JSONExtractString({raw_sql}))"


def _present_member_conditions(
    name_sql: str, is_empty_string_sql: str, *, exclude_key: str | None, declared_string_paths: Iterable[str]
) -> list[str]:
    conditions = []
    string_paths = ", ".join(escape_clickhouse_string(path) for path in declared_string_paths)
    if string_paths:
        conditions.append(f"not ({is_empty_string_sql} and {name_sql} in ({string_paths}))")
    if exclude_key is not None:
        conditions.append(f"{name_sql} != {escape_clickhouse_string(exclude_key)}")
    return conditions


def json_member_pairs_sql(
    document_sql: str,
    *,
    exclude_key: str | None = None,
    exclude_empty_key: str | None = None,
    declared_string_paths: Iterable[str] = (),
) -> str:
    """`"key":<raw json>` strings for the members of a JSON column.

    The cleaner stores an object or array as a string of its JSON text, and nothing records which strings those are.
    A string that is a valid JSON object or array therefore goes into the document as that object or array, whether
    the cleaner stored it or the SDK sent that text.

    The JSON type materializes a declared string path on every row as `''`, so under those keys an empty value means
    the key was absent and the pair is left out. An empty string under any other key was sent and stays.
    `exclude_empty_key` names a declared object path, such as the `$feature_flags` map, that every row has and that is
    left out when it is empty.
    """
    conditions = _present_member_conditions(
        "kv.1", "kv.2 = '\"\"'", exclude_key=exclude_key, declared_string_paths=declared_string_paths
    )
    if exclude_empty_key is not None:
        conditions.append(f"not (kv.1 = {escape_clickhouse_string(exclude_empty_key)} and kv.2 = '{{}}')")
    members = f"JSONExtractKeysAndValuesRaw(toJSONString({document_sql}))"
    if conditions:
        members = f"arrayFilter(kv -> {' and '.join(conditions)}, {members})"
    value = f"if({is_container_string_member_sql('kv.2')}, JSONExtractString(kv.2), kv.2)"
    return f"arrayMap(kv -> concat(toJSONString(kv.1), ':', {value}), {members})"


def _is_container_text_sql(text_sql: str) -> str:
    return f"(startsWith({text_sql}, '[') or startsWith({text_sql}, '{{')) and isValidJSON({text_sql})"


def json_value_sql(path_sql: str) -> str:
    """The JSON of the value at an undeclared path of a JSON column, or NULL when the row has no such key.

    A string prints quoted and a number or a Bool as it is. A string that is a valid JSON object or array prints as
    that object or array, the way `json_member_pairs_sql` puts it into a document.
    """
    text = f"CAST({path_sql}, 'Nullable(String)')"
    return f"if(isNull({path_sql}), NULL, if({_is_container_text_sql(text)}, {text}, toJSONString({path_sql})))"


def _feature_flag_variant_sql(value_sql: str) -> str:
    branches = ", ".join(
        f"{value_sql} = {escape_clickhouse_string(sentinel)}, {escape_clickhouse_string(variant)}"
        for sentinel, variant in FEATURE_FLAG_VARIANT_SENTINELS.items()
    )
    return f"multiIf({branches}, {value_sql})"


def feature_flag_pairs_sql(feature_flags_sql: str) -> str:
    """`"$feature/<key>":<value>` pairs plus the `"$active_feature_flags":[...]` pair, from a `$feature_flags` map.

    A boolean flag is stored as 'true' or 'false' and comes back as a JSON boolean. A variant comes back as a JSON
    string, with the cleaner sentinels mapped to the variant names. `$active_feature_flags` lists the flags not
    evaluated to off, in map order, and is present whenever the map has an entry. A flag sent as `null` is not in the
    map, so it has no pair.
    """
    flag_value = f"if(value in ('true', 'false'), value, toJSONString({_feature_flag_variant_sql('value')}))"
    prefix = escape_clickhouse_string(FEATURE_FLAG_PROPERTY_PREFIX)
    flag_pairs = (
        f"arrayMap((key, value) -> concat(toJSONString(concat({prefix}, key)), ':', {flag_value}), "
        f"mapKeys({feature_flags_sql}), mapValues({feature_flags_sql}))"
    )
    inactive_values = ", ".join(escape_clickhouse_string(value) for value in INACTIVE_FEATURE_FLAG_VALUES)
    active_flags = (
        f"toJSONString(mapKeys(mapFilter((key, value) -> value not in ({inactive_values}), {feature_flags_sql})))"
    )
    active_pair = f"if(empty({feature_flags_sql}), [], [concat('\"$active_feature_flags\":', {active_flags})])"
    return f"arrayConcat({flag_pairs}, {active_pair})"


def null_member_pairs_sql(null_keys_sql: str) -> str:
    """`"key":null` strings for the top-level keys that a null-keys array lists.

    An entry with a `.` is a nested path. The cleaner also drops a nested null from the container string it stores,
    so a nested null has no member here either. `%2E` is the stored spelling of a `.` inside one key.
    """
    return (
        f"arrayMap(key -> concat(toJSONString(replaceAll(key, '%2E', '.')), ':null'), "
        f"arrayFilter(key -> position(key, '.') = 0, {null_keys_sql}))"
    )


def feature_flag_null_keys_sql(null_keys_sql: str) -> str:
    """A null-keys array with each `$feature_flags.<key>` entry renamed to the `$feature/<key>` the SDK sent.

    The cleaner moves a `$feature/<key>` property into the `$feature_flags` map, so it records a flag sent as `null`
    under that path.
    """
    flag_path_prefix = f"{_FEATURE_FLAGS_KEY}."
    flag_key = f"substring(key, {len(flag_path_prefix) + 1})"
    renamed = f"concat({escape_clickhouse_string(FEATURE_FLAG_PROPERTY_PREFIX)}, {flag_key})"
    return (
        f"arrayMap(key -> if(startsWith(key, {escape_clickhouse_string(flag_path_prefix)}), {renamed}, key), "
        f"{null_keys_sql})"
    )


def json_document_sql(
    document_sql: str,
    *,
    exclude_empty_key: str | None = None,
    declared_string_paths: Iterable[str] = (),
    null_keys_sqls: Sequence[str] = (),
) -> str:
    """A JSON column as document text, built from its member pairs so declared defaults can be left out.

    Each of `null_keys_sqls` adds a null member for each top-level key it lists.
    """
    pairs = json_member_pairs_sql(
        document_sql, exclude_empty_key=exclude_empty_key, declared_string_paths=declared_string_paths
    )
    if null_keys_sqls:
        pairs = f"arrayConcat({', '.join([pairs, *map(null_member_pairs_sql, null_keys_sqls)])})"
    return f"concat('{{', arrayStringConcat({pairs}, ','), '}}')"


def person_document_sql(person_properties_sql: str, *, null_keys_sqls: Sequence[str] = ()) -> str:
    """The person properties column as document text, without the declared string defaults."""
    return json_document_sql(
        person_properties_sql,
        declared_string_paths=PERSON_PROPERTIES_DECLARED_STRING_PATHS,
        null_keys_sqls=null_keys_sqls,
    )


def event_document_sql(
    properties_sql: str,
    temporary_properties_sql: str,
    feature_flags_sql: str | None,
    *,
    null_keys_sqls: Sequence[str] = (),
) -> str:
    """The rebuilt document as JSON text. The caller wraps it in any restricted-key masking.

    `feature_flags_sql` is the flags map to rebuild from, already filtered of restricted flags, or None when every
    flag is hidden. The `$feature_flags` member of `properties` is left out because its entries come back as
    `$feature/<key>` pairs. Each of `null_keys_sqls` adds a null member for each top-level key it lists, and for each
    flag sent as `null` unless every flag is hidden.
    """
    pairs = [
        json_member_pairs_sql(
            properties_sql,
            exclude_key=_FEATURE_FLAGS_KEY,
            declared_string_paths=EVENTS_PROPERTIES_DECLARED_STRING_PATHS,
        )
    ]
    if feature_flags_sql is not None:
        pairs.append(feature_flag_pairs_sql(feature_flags_sql))
    pairs.append(json_member_pairs_sql(temporary_properties_sql))
    if feature_flags_sql is not None:
        null_keys_sqls = [feature_flag_null_keys_sql(null_keys_sql) for null_keys_sql in null_keys_sqls]
    pairs.extend(map(null_member_pairs_sql, null_keys_sqls))
    return f"concat('{{', arrayStringConcat(arrayConcat({', '.join(pairs)}), ','), '}}')"


def _json_members_match_sql(
    document_sql: str,
    matches: Callable[[str], str],
    *,
    in_json_text: bool,
    exclude_key: str | None = None,
    declared_string_paths: Iterable[str] = (),
) -> str:
    name, value = f"replaceAll(name, {_ENCODED_DOT_SQL}, '.')", "value"
    if in_json_text:
        name, value = f"toJSONString({name})", f"if({_is_container_text_sql(value)}, {value}, toJSONString({value}))"
    conditions = [
        *_present_member_conditions(
            "name", "value = ''", exclude_key=exclude_key, declared_string_paths=declared_string_paths
        ),
        f"({matches(value)} or {matches(name)})",
    ]
    return (
        f"arrayExists((name, value) -> {' and '.join(conditions)}, "
        f"JSONAllPaths({document_sql}), JSONAllValues({document_sql}))"
    )


def person_document_matches_sql(
    person_properties_sql: str, matches: Callable[[str], str], *, in_json_text: bool
) -> str:
    """Whether `matches` holds for a name or a value of `person_document_sql`, without building the document."""
    return _json_members_match_sql(
        person_properties_sql,
        matches,
        in_json_text=in_json_text,
        declared_string_paths=PERSON_PROPERTIES_DECLARED_STRING_PATHS,
    )


def event_document_matches_sql(
    properties_sql: str,
    temporary_properties_sql: str,
    feature_flags_sql: str,
    matches: Callable[[str], str],
    *,
    in_json_text: bool,
) -> str:
    """Whether `matches` holds for a name or a value of `event_document_sql`, without building the document.

    `matches` prints a substring test of the SQL it gets. With `in_json_text` it gets each name and value as the
    document escapes them, see `wildcard_needs_json_text`. The entries of `$active_feature_flags` are flag names, so the
    test of `$feature/<key>` covers them.
    """
    flag_name = f"concat({escape_clickhouse_string(FEATURE_FLAG_PROPERTY_PREFIX)}, key)"
    flag_value = _feature_flag_variant_sql("value")
    if in_json_text:
        flag_name, flag_value = f"toJSONString({flag_name})", f"toJSONString({flag_value})"
    conditions = [
        _json_members_match_sql(
            properties_sql,
            matches,
            in_json_text=in_json_text,
            exclude_key=_FEATURE_FLAGS_KEY,
            declared_string_paths=EVENTS_PROPERTIES_DECLARED_STRING_PATHS,
        ),
        f"arrayExists((key, value) -> {matches(flag_name)} or {matches(flag_value)}, "
        f"mapKeys({feature_flags_sql}), mapValues({feature_flags_sql}))",
        f"(notEmpty({feature_flags_sql}) and {matches(escape_clickhouse_string('$active_feature_flags'))})",
        _json_members_match_sql(temporary_properties_sql, matches, in_json_text=in_json_text),
    ]
    return f"or({', '.join(conditions)})"
