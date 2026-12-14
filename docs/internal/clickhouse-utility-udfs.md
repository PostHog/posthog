# ClickHouse utility UDFs

`JSONCleanPostHogEventProperties` groups `$feature/<key>` event properties into `$feature_flags`.
Before emitting JSON for insertion, it sorts the keys in `$feature_flags` alphabetically using case-sensitive string order.
This also applies to existing `$feature_flags` objects, after cleanup resolves duplicates.
A flag value that is the JSON string `"false"` or `"true"` (a variant named false or true) is stored as `$false` or `$true`, so it stays distinct from a boolean flag (JSON `false` or `true`, which the typed map stores as `false` or `true`).
`$false` and `$true` are reserved variant keys; the flag API rejects them.
Flag values and person-property ordering follow the existing cleanup rules.

Invalid scalar and array `$feature_flags` values are replaced with an empty map and retained in
`$unparseable_properties`. This keeps malformed
map values from failing insertion into the typed JSON column while preserving unrelated properties.

See [the utility UDF README](../../clickhouse-udfs/util/README.md) for build and integration-test commands.
The utility module and CI use Go 1.27.3, declared in `clickhouse-udfs/util/go.mod`.
Rebuild all utilities for Linux amd64 and arm64 with `./scripts/build.sh` whenever this version changes; CI verifies the checked-in binaries.
Changes to `posthog/user_scripts` no longer dispatch the separate UDF publishing workflow on pushes to master.

The event, person, and temporary cleaners reuse at most 4,096 parser nodes across rows.
Recycled nodes keep small backing arrays for reuse and release larger arrays whose capacity exceeds twice their used length, so a wide row does not make later small rows repeatedly clear oversized arrays.
They clear references across the remaining backing arrays, including entries removed during cleanup, so borrowed property keys do not retain previously processed input rows.
The parser validates discarded properties without allocating their value trees or decoding their strings into buffers.
Lookup maps exceeding 4,096 entries are released.
Output and decoded-string buffers larger than 64 KiB are released when their capacity exceeds twice the next input row's length.
Each worker uses 64 KiB input and output buffers and borrows ordinary input rows directly from the reader.
Rows exceeding the reader buffer are assembled into an owned slice without imposing a new row-size limit.
These limits bound reuse, not the size of an accepted property: a large retained document still needs memory proportional to its contents.

### Objects and arrays are stored as strings

The event, person, and temporary cleaners write every top-level object and array as a JSON string of canonical text.
The cleaner parses the value and writes it back with no whitespace and with the keys of every object in byte order.
It escapes strings the way ClickHouse prints them from a properties document with `JSONExtractRaw`, so `caf\u00e9` is stored as `café`.
Two values with the same content therefore have the same string, so grouping by the property or comparing it compares the content.
Numbers are copied as they were sent, so `2.0` and `2` stay different, and `null` fields and duplicate keys inside the value are kept.
A search for a substring of the value, such as a file path in a stack trace, matches the stored string.
A read of the whole value returns the string, and a read of a field inside it parses the string.

The event `$feature_flags` map is the exception: it stays an object, because it feeds a typed map column.
A flag value that is an object or array is stored as a string in that map.

The cleaners do not coerce any property to an array.
`$exception_list`, the `$exception_*` lists and `$mcp_listed_tool_names` are stored like any other property, so a scalar stays a scalar.

A string that was sent as a string is stored unchanged.
A stored string that starts with `{` or `[` can therefore be either a nested value or text the SDK sent, and readers treat both the same way.

ClickHouse does not infer a type for a value inside a string, so the cleaners set no limit on array nesting.
The JSON depth limit of 300 still applies: the cleaners preserve a document that exceeds it verbatim as an escaped JSON string under `$unparseable_properties`.
The rejected document's original properties are no longer available as individually queryable JSON paths.
The temporary cleaner emits `{}` because the permanent cleaner preserves the original input, including temporary properties.
Run both event cleaners on the original document to retain that guarantee.
Malformed JSON still fails instead of entering this quarantine path.

The destination table must declare no typed array or object path other than `$feature_flags`, and its readers must parse nested values from strings.

### `JSONCleanPostHogEvent(properties, person_properties)`

One call per event row for the native JSON events table. It takes the raw event and person properties, parses each document once, and returns a named tuple:

| Field                            | Type            | Content                                                                       |
| -------------------------------- | --------------- | ----------------------------------------------------------------------------- |
| `properties`                     | `String`        | What `JSONCleanPostHogEventProperties` returns                                |
| `temporary_properties`           | `String`        | What `JSONCleanPostHogTemporaryProperties` returns                            |
| `person_properties`              | `String`        | What `JSONCleanPostHogPersonProperties` returns                               |
| `properties_null_keys`           | `Array(String)` | Paths of the object fields removed from `properties` because they were `null` |
| `temporary_properties_null_keys` | `Array(String)` | The same for `temporary_properties`                                           |
| `person_properties_null_keys`    | `Array(String)` | The same for `person_properties`                                              |

The typed JSON column cannot store `null`, so the cleaners drop null fields. The null-key arrays keep the difference between a property sent as `null` and one never sent, but no reader uses them, so every read sees a field sent as `null` as missing. Whole-document reads (HogQL `SELECT properties` and `person.properties`, the events API, the native batch export source) leave it out of the document they rebuild with the shared builder in `posthog/hogql/printer/events_json_document.py`. `JSONHas(properties, 'plan')` returns 0 for it. Only top-level fields are dropped and recorded: a `null` inside an object or array stays in the stored string, so `{"user":{"plan":null}}` records nothing. The exception is a `null` flag, which is dropped from the `$feature_flags` map and recorded as `$feature_flags.<key>`. A dot inside one key is written as `%2E`, the spelling `json_type_escape_dots_in_keys` uses, so `{"a.b":null}` records `a%2Eb`. A `%` is not escaped, so a key sent with a literal `%2E` reads back with a dot, the same as the JSON column returns a stored value under that key. A path that still holds a value after duplicate handling is not recorded, so `{"a":null,"a":1}` records nothing. The paths of one document can use at most 256 KiB. If they need more, that document records no null keys, and its cleaned properties are unchanged. A path repeats every key above it, so without this limit a small document with a long key and many null children could produce gigabytes of paths.

The native export's separate `$set`, `$set_once`, `$unset` and `$group_set` columns read from the rebuilt document too.
HTTP batch exports construct `$set` from each event's stored `person_properties` only when `$set` is absent from the rebuilt event properties and the person-properties document is nonempty.
Existing `$set` values are preserved, and empty or missing person properties do not add `$set`.
When migrating between PostHog projects, normal ingestion applies these updates to the person and enriches the imported event, so its person properties can differ from the source event.

The function never fails. Blank input becomes `{}`. Malformed, non-object, or too-deep input comes back quarantined under `$unparseable_properties` in that document, with `{}` temporary properties and no null keys, so the calling SQL needs no `isValidJSON` guards. Rows travel as `JSONEachRow` in both directions and the executable pool reads a chunk header before each batch.

Read every field off one alias so the process runs once per row:

```sql
SELECT cleaned.properties, cleaned.temporary_properties, cleaned.properties_null_keys
FROM (SELECT JSONCleanPostHogEvent(properties, person_properties) AS cleaned FROM events)
```

```sql
SELECT JSONCleanPostHogEvent('{"$set":{"score":7},"$feature/demo":"control","plan":null,"custom":"kept"}', '{"email":null}');
-- ('{"custom":"kept","$feature_flags":{"demo":"control"}}','{"$set":"{\\"score\\":7}"}','{}',['plan'],[],['email'])
```

### `JSONCleanPostHogEventForExport(properties, person_properties)`

It takes the same arguments as `JSONCleanPostHogEvent` and returns the same named tuple.
Each document is the JSON value that a read of the native JSON events table returns for that input.
A table filled from this function therefore holds the documents a batch export of the events table sends, and its view needs no cast into the JSON type and no document builder.
The null-key arrays are the ones `JSONCleanPostHogEvent` returns.

The function applies the rules of that cast and of the builder in `posthog/hogql/printer/events_json_document.py`:

- A top-level object or array is JSON, not a string. A string that holds a valid JSON object or array is written as that object or array too, because the stored column cannot tell the two apart. "Valid" means what ClickHouse's `isValidJSON` accepts.
- `properties` also holds the members of `temporary_properties`, after its own.
- Under a path the events table declares as a string, a number or boolean is a string, and an empty string is left out. A number with a fraction or an exponent is written the way ClickHouse prints a `Float64`, so `1.50` becomes `"1.5"` and `1e3` becomes `"1000"`.
- Every value of the `$feature_flags` map is a string. An object or array flag value is the JSON text ClickHouse prints for it. An empty map is left out.
- `%2E` in a key reads back as a dot. When two keys read back as one path, the first one stays.
- A number with a fraction or an exponent that ClickHouse prints as an integer outside the `Int64` and `UInt64` ranges is a string, such as `2e19`. Every other number keeps the text it was sent with, so the document can spell a number differently from a read of the events table while the value is the same.
- A top-level number outside the `Float64` range, or one anywhere in the flags map, fails the cast in the events view. The document is then `{"$unparseable_properties": ...}` with the raw input, and for temporary properties it is `{}`.

A change to the declared paths, the JSON column types, or the builder needs the matching change in `clickhouse-udfs/util/cmd/json_clean_posthog_event_properties_udf/export.go`.

```sql
SELECT JSONCleanPostHogEventForExport('{"$set":{"score":7},"$browser_version":120,"plan":null,"tags":["a"]}', '{"email":null}');
-- ('{"$browser_version":"120","tags":["a"],"$set":{"score":7}}','{"$set":{"score":7}}','{}',['plan'],[],['email'])
```

### `JSONCleanPostHogTemporaryProperties(json)`

Accepts a JSON object and retains only the following top-level properties. A dotted key is one flat key, so `$set.foo` is not retained; a key that starts with `$sdk_debug_` is, except `$sdk_debug_current_session_duration`. It uses the event cleaner's null-field removal, duplicate handling, integer protection, and string storage for objects and arrays. Non-object input fails.

| Category                      | Allowlist                                                                                                                                        |
| ----------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| Person and group instructions | `$set`, `$set_once`, `$unset`, `$group_set`                                                                                                      |
| SDK diagnostics               | Every `$sdk_debug_*` property, except `$sdk_debug_current_session_duration`                                                                      |
| Flag diagnostics              | `$feature_flag_request_id`                                                                                                                       |
| Replay diagnostics            | `$debug_first_full_snapshot_timestamp`, `$snapshot_max_depth_exceeded`, `$sess_rec_flush_size`                                                   |
| Replay configuration          | `$session_recording_remote_config`, `$session_recording_network_payload_capture`, `$session_recording_canvas_recording`, `$replay_script_config` |
| Transport diagnostics         | `$lib_rate_limit_remaining_tokens`, `$lib_custom_api_host`                                                                                       |

`$feature_flag_request_id` moves to temporary properties on every event type. `$debug_images` remains in permanent properties. Feature-flag payloads and `$active_feature_flags` are excluded from both outputs. Matching applies only at the root: a custom object's nested `$set` is not a temporary property.

Run both cleaners on the original JSON; the event cleaner has already discarded the temporary properties. Apply person/group instructions before splitting stored event properties. Retention belongs to the destination column's TTL and insertion time; this function does not expire data itself.

```sql
WITH '{"$set":{"score":7},"$sdk_debug_probe":true,"$sdk_debug_current_session_duration":42,"$feature_flag_request_id":"request-example","custom":"kept"}' AS raw_properties
SELECT
    JSONCleanPostHogEventProperties(raw_properties) AS properties,
    JSONCleanPostHogTemporaryProperties(raw_properties) AS temporary_properties;
-- properties: {"$sdk_debug_current_session_duration":42,"custom":"kept"}
-- temporary_properties: {"$set":"{\"score\":7}","$sdk_debug_probe":true,"$feature_flag_request_id":"request-example"}
```

Both functions use the same executable. The temporary entry point uses `--temporary-properties` with the existing chunk protocol.

Documents exceeding the shared depth limit produce `{}` in the temporary output; the permanent cleaner quarantines the original document.

Native events retain `temporary_properties` for 60 days after insertion, including historical events; TTL merges clear the column asynchronously.
On native events, HogQL reads a property in this allowlist from `temporary_properties`: property access such as `properties.$set.email`, filters, `JSONHas`, `JSONLength`, `JSONType`, the `JSONExtract*` functions with the property as their first key, and `JSON_VALUE` with the property as the first member of its path.
These functions reject a first key computed per row, because such a key can name a moved property.
A whole-document read of `properties`, such as `SELECT properties`, `toString(properties)`, a batch export or the events API, adds these properties back from `temporary_properties`, so the document matches what the SDK sent for 60 days after insertion. After that the properties are absent from every read.
`is_temporary_event_property` in `posthog/clickhouse/events_json.py` mirrors the allowlist, so update both together.
Fresh installations use the updated schema definitions. Existing tables require a manual schema rollout and feature-flag query compatibility before native reads are enabled.

Queries on `events_json` derive `$active_feature_flags` from the `$feature_flags` map, excluding empty and `false` values and restricted flags. `$false` and `$true` count as active, and reads of `$feature/<key>`, `$feature_flags.<key>` and the `$feature_flags` map return them as `false` and `true`. A whole-document read of `properties` rebuilds the document the SDK sent: one `$feature/<key>` per map entry, a boolean flag as JSON `true` or `false` and a variant as a string, plus `$active_feature_flags`, and no `$feature_flags` object. A flag sent as a number, object or array comes back as a JSON string, because the map stores every value as text. Restricted flags are left out of both. A JSON function over `properties`, such as `JSONExtractArrayRaw(properties, '$active_feature_flags')`, reads that rebuilt document. Batch exports of the whole `$feature_flags` map return the sentinels as stored; single-flag export fields and filters map them back. Array order follows the stored map rather than the original SDK evaluation order. No separate active-flags column is required.

Feature-flag scalar reads still use JSON string encoding when requested: a `control` variant
becomes `"control"` through `toJSONString`, and `JSONExtractString` returns `control`.

A HogQL JSON function on `events_json` whose first key is `$feature/<key>`, `$active_feature_flags` or `$feature_flags` reads the flags map directly instead of the rebuilt document, also when the document is `toString(properties)`.
The result is the same as reading the rebuilt document, because the value is serialized the way the SDK sent it: a boolean flag as JSON `true` or `false`, a variant as a JSON string, with the sentinels mapped back.
The original function still determines the return type, the missing-value default and any deeper keys.
Key listings of the whole document, `properties` selected through a subquery, and `JSON_VALUE` (whose second argument is a JSONPath, not a key) keep reading the rebuilt document.
A `LIKE` or `ILIKE` search of a whole `events_json` document, such as `toString(properties) ILIKE '%text%'`, tests each stored name and value without rebuilding the document.
It still searches the rebuilt document when the pattern can match across a name and a value, as `'%"plan":"free"%'` can, or when the user running the query cannot see every property of that column (a hidden person property counts, because it hides `$set.<name>` in event properties).
One result can differ from the rebuilt document: a pattern without `_` no longer matches the letters of a JSON escape, such as the `n` of `\n`.
A JSON function with a key computed per row fails the query when the key names `$feature/<key>` or `$active_feature_flags`, because no stored document holds those keys.
The legacy table stores flags as sent, so HogQL reads every flag property there as stored, `$feature_flags` included.

### Benchmarking the cleaner

`BenchmarkProcessFixture` measures cleaning with a reused processor and output buffer.
One fixture operation processes the entire supplied file, so divide allocations and elapsed time by its row count for per-row figures.

To use the public [JSONBench Bluesky dataset](https://github.com/ClickHouse/JSONBench), run these commands from `clickhouse-udfs/util`:

```sh
mkdir -p /tmp/cleaner-bench
curl -fL https://clickhouse-public-datasets.s3.amazonaws.com/bluesky/file_0001.json.gz -o /tmp/cleaner-bench/bluesky.json.gz
gzip -dk /tmp/cleaner-bench/bluesky.json.gz
head -n 10000 /tmp/cleaner-bench/bluesky.json > /tmp/cleaner-bench/sample.json
BENCH_FILE=/tmp/cleaner-bench/sample.json go test -run '^$' -bench Fixture -benchmem -cpu=1 -count=5 ./cmd/json_clean_posthog_event_properties_udf
go test -run '^$' -bench Process -benchmem -cpu=1 -count=5 ./cmd/json_clean_posthog_event_properties_udf
```

For whole-file throughput and process memory, build the executable and process the decompressed file directly.
Keep decompression outside the timed command and compare output hashes before interpreting timings.
On macOS, `/usr/bin/time -l` reports peak RSS in bytes; on Linux, `/usr/bin/time -v` reports it in KiB.

```sh
go build -o /tmp/cleaner-bench/cleaner ./cmd/json_clean_posthog_event_properties_udf
GOMAXPROCS=1 /usr/bin/time -l /tmp/cleaner-bench/cleaner < /tmp/cleaner-bench/bluesky.json > /dev/null
```

#### Results recorded September 8, 2026

Baseline: commit `8044a57049952b3423b5e26a8d85ddb1bb8e6953`.
Host: Apple M4 Pro, macOS arm64, Go 1.25.5.
The Bluesky file contains 1,000,000 rows and 480,778,277 bytes, including newlines.
Its decompressed SHA-256 is `7beb29f6c036fe784754ff34d68d1f216c6cc89de12155da06f725bdf5c8536e`.
Native executable results are medians of seven runs with `GOMAXPROCS=1`, alternating baseline, first-pass, and final binaries, with cached file input and output sent to `/dev/null`.
RSS is the median of each run's maximum resident set size, not live heap size.

| Workload                                   |  Before | First pass |   Final | Speedup | Peak RSS before / final |
| ------------------------------------------ | ------: | ---------: | ------: | ------: | ----------------------: |
| Bluesky, event executable                  |  2.04 s |     0.86 s |  0.57 s |   3.58× |        24.50 / 8.62 MiB |
| Bluesky, person executable                 |  1.87 s |     0.77 s |  0.52 s |   3.60× |        23.48 / 8.62 MiB |
| Bluesky, temporary executable              |  1.34 s |     0.52 s |  0.32 s |   4.19× |        23.83 / 3.72 MiB |
| Large discarded payloads, event executable |  0.58 s |     0.30 s |  0.15 s |   3.87× |        30.36 / 8.55 MiB |
| Bluesky, event UDF inside ClickHouse       | 2.080 s |    0.952 s | 0.710 s |   2.93× |            Not measured |

The discarded-payload file repeats the synthetic `BenchmarkProcessWorkloads/dropped` row 1,000 times, totaling 172,018,000 bytes.
Its repeated shape exercises disposal of large object arrays; it is not representative of every event distribution.
All four executable comparisons produced identical SHA-256 output hashes for all three versions.
A further 10,000 generated objects containing duplicate and dotted keys, exceptional values, large integers, and PostHog-specific properties produced identical output hashes in all three modes.
Bluesky exercises real nested JSON and strings, but does not contain PostHog's special property names, so synthetic workloads cover those transformations separately.

ClickHouse measurements used version 26.6.2.158 in Docker on the same host, with the dataset copied into the container.
All three executable-pool functions used the repository's `Raw` format and chunk headers.
Results are medians of seven alternating query runs after one warmup for each of the three binaries:

```sql
SELECT sum(length(CleanBefore(json)))
FROM file('bluesky.json', 'JSONAsString', 'json String')
SETTINGS max_threads = 1, max_block_size = 65536;
-- Repeat with CleanAfter, backed by the optimized executable.
```

All three versions returned `479709047`.
A separate `countIf(CleanBefore(json) != CleanAfter(json))` comparison across the million rows returned zero.
These timings include file parsing and UDF transport; they do not measure inserts, JSON-column type inference, or production concurrency.

Microbenchmark results are medians of five alternating runs with `-cpu=1 -benchtime=500ms`.
They measure parser work separately from whole-process memory.

| Workload                                  |   Before | First pass |    Final | Allocations before / final |
| ----------------------------------------- | -------: | ---------: | -------: | -------------------------: |
| Bluesky, 10,000 rows                      | 16.10 ms |    7.30 ms |  4.76 ms |                  301 / 268 |
| Transformation fixture, 256 rows          | 396.8 µs |   247.3 µs | 205.0 µs |                  1,024 / 0 |
| Clean object                              | 378.4 ns |   229.3 ns | 138.7 ns |                      0 / 0 |
| Wide object, 256 keys                     | 17.96 µs |   17.36 µs | 13.86 µs |                      0 / 0 |
| Dotted object, 256 keys                   | 42.55 µs |   40.72 µs | 25.63 µs |                     19 / 0 |
| Escaped string                            | 27.23 µs |   16.24 µs | 15.70 µs |                      1 / 1 |
| Large discarded payload                   | 581.7 µs |   244.2 µs | 127.7 µs |                  4,139 / 0 |
| Temporary payload filtered from event     | 10.27 µs |    5.30 µs |  2.90 µs |                      9 / 0 |
| Feature flags and exception normalization | 707.0 ns |   512.7 ns | 417.5 ns |                      1 / 1 |

The first pass removed discarded-value allocations, per-row input copies, redundant traversals, and oversized I/O buffers.
Repeated CPU profiles then identified depth-counter updates, scalar recursion, string classification, recycling, and root-key hashing as remaining costs.
The final version passes depth explicitly, skips no-op scalar cleanup while preserving depth checks, classifies string bytes with a 256-byte table, avoids redundant copies, and replaces the fixed discard map with a string switch.
The final Bluesky CPU profile attributes approximately 31% of samples to string parsing, 10% to recycling, and 7% to duplicate checking, including callees.
Two portable eight-byte string-scanning experiments were rejected because they did not improve Bluesky and slowed escaped strings or small objects.

Validation covered the module's unit tests, race detector, `go vet`, both Linux architecture builds, and the ClickHouse stateless fixtures, including quarantine-to-JSON casts.
Temporary differential fuzzing against the baseline compared output bytes and error acceptance across all three modes for approximately 12 million inputs during the first pass, then 988,086 additional generated inputs on the final implementation.
Regression tests cover malformed discarded values, duplicate handling in wide objects, every string byte at multiple offsets, escaped rows exceeding the I/O buffer, truncated chunks, processor recovery, and retained-memory limits.

These local measurements should be repeated on deployment hardware before estimating fleet capacity.

### `JSONDropKeysPool(json, keys)`

Removes the given keys from a JSON document and returns the result as a `String`.
It produces the same output as `JSONDropKeys(keys)(json)`.
Each key is a dot-separated path, such as `properties.secret`.
A dotted key name and the nested path it spells are the same property, so `a.b` drops both `{"a.b":1}` and `{"a":{"b":1}}`.
The function removes matching keys and leaves the rest of the document in its original shape.

```sql
SELECT JSONDropKeysPool('{"a":1,"b":{"c":2,"d":3}}', ['a', 'b.c']);
-- {"b":{"d":3}}
```

`JSONDropKeys` receives its keys as a query parameter in the command line.
ClickHouse accepts parameters only for the `executable` type, which starts a new process for every block.
`JSONDropKeysPool` receives the keys as a regular argument, so it can use `executable_pool`.
The worker stays alive across blocks and queries, and the keys can differ between rows.
The worker keeps the parsed filter for the most recent key array and parses it again only when the array changes.

Both functions use the `json_drop_keys_udf` executable. The pool entry point uses `--row-binary` with chunk headers.
RowBinary transport lets the JSON contain raw newlines and tabs.
Malformed JSON, truncated chunks, a JSON value above 1 GiB, more than 65,536 keys, and a key above 64 KiB fail the query.
Both functions return an empty string for an empty input value, which legacy events JSON columns can hold.

With 1,000,000 small synthetic rows, `max_threads = 1`, and ClickHouse 26.6.2.158 on an Apple M4 Pro, best of three runs, recorded September 24, 2026:

| `max_block_size` | `JSONDropKeys` | `JSONDropKeysPool` |
| ---------------- | -------------: | -----------------: |
| 65,536           |        0.346 s |             0.26 s |
| 8,192            |        0.873 s |             0.30 s |
| 1,024            |        4.885 s |            0.504 s |

A `countIf` comparison of both functions over the same rows returned zero differences.
These timings measure process startup and transport, not production block sizes or concurrent load.

### `decompress(data, codec)`

Returns the exact decompressed bytes as a ClickHouse `String`, including NUL, newlines, and non-UTF-8 bytes.
Both inputs are regular SQL arguments, so the codec can vary between rows in an `executable_pool`.
The worker uses RowBinary transport with row-count headers and flushes after each chunk, allowing ClickHouse to reuse it across blocks and queries.
See [ClickHouse's executable UDF documentation](https://clickhouse.com/docs/reference/functions/regular-functions/udf) for the argument and pool protocol.

| Codec             | Input                                                                  |
| ----------------- | ---------------------------------------------------------------------- |
| `GZIP`            | GZIP stream, including concatenated members.                           |
| `ZSTD`            | Zstandard frames, including concatenated frames.                       |
| `LZ4`             | Standard LZ4 frames.                                                   |
| `LZ4Block`        | Raw LZ4 block without a size prefix.                                   |
| `LZ4SizePrefixed` | Four-byte little-endian uncompressed size followed by a raw LZ4 block. |

Names are case-insensitive. An empty codec auto-detects GZIP, ZSTD, or framed LZ4, including ZSTD/LZ4 streams with leading skippable metadata frames.
Raw and size-prefixed blocks require an explicit codec because they have no identifying magic bytes.
`LZ4` always means the standard frame format; it does not select the replay envelope.

```sql
SELECT decompress(unhex('170000006068656c6c6f200600d06f2068656c6c6f2068656c6c6f'), 'LZ4SizePrefixed');
-- hello hello hello hello

SELECT decompress(compressed_body, 'ZSTD') FROM messages;
SELECT decompress(base64Decode(encoded_body), '') FROM messages;
```

The replay producer in `rust/capture/src/serialization/mod.rs` uses `LZ4SizePrefixed` and marks those Kafka values with `content-encoding: lz4`.
Read the message value into a raw `String`, decompress it, then parse its JSON.
Kafka record-batch compression is handled by the Kafka client separately.
The function does not pass through uncompressed messages: select which rows need decoding using the message's encoding metadata.
When using `if` to mix compressed and plain rows, set `short_circuit_function_evaluation = 'force_enable'` so the UDF only receives the compressed branch.

Each compressed input is limited to 65 MiB and each decoded value to 64 MiB.
The extra input allowance accommodates compression overhead near the output limit.
Invalid frames, unsupported codecs, truncated transport, size-limit violations, and incorrect envelope sizes fail the query.
Framed codec checksums are validated when present; raw LZ4 blocks have no checksum, so a damaged block that still decodes cannot always be detected.
A size-prefixed block must produce exactly the declared number of bytes.

Workers reuse GZIP and LZ4 readers, the ZSTD decoder, and input/output buffers.
ZSTD uses `DecodeAll` to decode directly into a reusable slice.
Input and output transport buffers are 64 KiB each, down from 4 MiB each in the archived implementation.
Buffers retain their high-water capacity for the worker's lifetime, and each codec can retain separate output storage; the value limit is not a total worker-memory limit.
`LZ4Block` reserves the full 64 MiB output capacity because it has no size metadata; `LZ4SizePrefixed` grows its output buffer to the declared size instead.

The build script, architecture launcher, unversioned function configuration, deployment manifests, and existing utility-UDF CI include the decompressor.
Installing those artifacts makes the function available; this change does not alter Kafka table definitions or materialized views.

Run its unit tests and repeat the synthetic decoding benchmarks from `clickhouse-udfs/util`:

```sh
go test ./cmd/decompress_udf -timeout 30s
go test -run '^$' -bench BenchmarkDecompress -benchmem -cpu=1 -count=3 ./cmd/decompress_udf
```

#### Decompression measurements, September 10, 2026

Baseline: archived `PostHog/clickhouse-util-udfs` commit `92a3dd0c0ce81adada0440144acbdf12ef5beec2`.
Both implementations used Go 1.27.1 on an Apple M4 Pro, macOS arm64, with identical compression-library versions.
The microbenchmark repeats synthetic JSON to make 1 KiB and 64 KiB payloads and reuses one processor after warmup.
Results below are medians of three alternating before/after runs with `-cpu=1 -benchtime=200ms`.

| Workload     | Before    | After     | Speedup | Allocated bytes per row, before / after |
| ------------ | --------- | --------- | ------- | --------------------------------------- |
| GZIP, 1 KiB  | 2,616 ns  | 715 ns    | 3.66×   | 41,256 / 24                             |
| GZIP, 64 KiB | 15,841 ns | 12,764 ns | 1.24×   | 41,256 / 24                             |
| ZSTD, 1 KiB  | 1,489 ns  | 1,312 ns  | 1.13×   | 72 / 0                                  |
| ZSTD, 64 KiB | 20,234 ns | 19,198 ns | 1.05×   | 72 / 0                                  |

LZ4 reader reuse reduces allocations from 488 to 136 bytes per row.
Raw LZ4 decoding uses the same library primitive as before; its decoding speed is effectively unchanged.
The new size-prefixed variant avoids reserving a full 64 MiB buffer for a small block.

Whole-query GZIP measurements used ClickHouse 26.6.2.158 in Docker on the same host.
The baseline used `executable`; the new function used `executable_pool` with chunk headers.
Each result is the median of five alternating measurements after one warmup, using `max_threads=1` and `max_block_size=8192`.

| Workload             | Before | After  | Speedup |
| -------------------- | ------ | ------ | ------- |
| 100,000 rows × 1 KiB | 432 ms | 110 ms | 3.93×   |
| 10,000 rows × 64 KiB | 714 ms | 464 ms | 1.54×   |

Queries summed `length(decompress(materialize(unhex(payload_hex)), materialize('GZIP')))` over `numbers(row_count)` to prevent constant folding.
Separate byte-for-byte comparisons found zero differing rows for both workloads.
These highly compressible, repeated payloads measure decoding and UDF transport, not Kafka ingestion, JSON parsing, or production capacity.

#### Codec dispatch and native Zstandard follow-up

Codec dispatch uses `strings.EqualFold`, avoiding an uppercase-string allocation for mixed-case codec names.
For `LZ4SizePrefixed` on the 1 KiB synthetic workload, median decoding time fell from 92.39 ns to 58.67 ns, a 36.5% reduction.
Allocated bytes fell from 16 to zero per row. These are three-sample medians with `-cpu=1 -benchtime=500ms` on the same macOS arm64 host.
The existing round-trip cases cover original, lowercase, and uppercase codec names.

A separate benchmark compared the Go processor with a direct CGO call to `ZSTD_decompressDCtx`.
It reused a decoder context and a 64 MiB output buffer on both sides, included the CGO call overhead, and verified identical output before timing.
Compression and warmup were excluded; the two decoders received identical frames from the Go encoder at its default compression level.
Payloads contained repeated text, deterministic varied event text, or pseudorandom bytes at 1 KiB, 64 KiB, and 1 MiB.
Text was truncated to the exact benchmark size; no JSON parsing was performed.

Linux results used Go 1.27.1, klauspost/compress v1.19.1, Debian Bookworm libzstd 1.5.4, and glibc 2.36 in an arm64 Docker container on the Apple M4 Pro.
Values below are three-sample medians with `-cpu=1 -benchtime=200ms`.

| Input              | Size   | Go decoder | Native via CGO | Native throughput / Go |
| ------------------ | ------ | ---------- | -------------- | ---------------------- |
| Varied event text  | 1 KiB  | 2.437 µs   | 2.003 µs       | 1.22×                  |
| Varied event text  | 64 KiB | 33.445 µs  | 23.549 µs      | 1.42×                  |
| Varied event text  | 1 MiB  | 472.654 µs | 336.296 µs     | 1.41×                  |
| Repeated text      | 64 KiB | 20.042 µs  | 5.082 µs       | 3.94×                  |
| Pseudorandom bytes | 64 KiB | 3.656 µs   | 4.023 µs       | 0.91×                  |
| Pseudorandom bytes | 1 MiB  | 65.406 µs  | 68.503 µs      | 0.95×                  |

On macOS arm64 with libzstd 1.5.7, native throughput was 1.18–1.31× Go's for varied event text, and 4.72× for the repeated 64 KiB input.
That repeated input compressed to only 77 bytes; its speedup should not be treated as representative.
The macOS and Linux results use different library versions and execution environments, so they do not isolate a libc or version effect.
Neither run measures production CPUs, ClickHouse transport, Kafka ingestion, or concurrent queries.
Go allocation counters do not include C allocations.

Both implementations passed checks for valid and empty frames, unknown content size, concatenated frames, skippable metadata, checksum errors, truncated frames, and output limits.
This is a bounded compatibility check, not an exhaustive audit; the benchmark's direct native API does not implement every policy of the Go UDF, including its window-size restriction.

Native Zstandard is not integrated into the UDF. Both Linux artifacts still build with `CGO_ENABLED=0` and contain no native Zstandard dependency.
A direct C binding requires CGO and a target C toolchain/library. Disabling CGO excludes files importing `C`; it does not automatically select another decoder.
Dynamic native libraries also introduce target ABI and library-version dependencies. See the [Go CGO documentation](https://pkg.go.dev/cmd/cgo).
