# FileMaker Server serves OData v4 at this path. OttoFMS proxies the same API under `/otto`
# and accepts its API keys as bearer tokens there.
ODATA_PATH = "/fmi/odata/v4"
OTTO_ODATA_PATH = "/otto/fmi/odata/v4"

# FileMaker Server caps a page at 10,000 rows. A smaller page keeps wide tables well under the
# response size cap and gives the resume cursor finer steps.
PAGE_SIZE = 1000

# FileMaker's record id and modification counter. They are not in `$metadata`, and the server
# only returns them when the request sends the `fmodata.include-specialcolumns` preference.
ROWID = "ROWID"
ROWMODID = "ROWMODID"
SPECIAL_COLUMNS = (ROWID, ROWMODID)

# Container fields come back as binary payloads or download URLs, not as data a warehouse
# table can use, so they are never requested.
CONTAINER_EDM_TYPES = frozenset({"Edm.Binary", "Edm.Stream"})

# The column picker shows these labels. They are FileMaker's own field type names.
EDM_TYPE_LABELS = {
    "Edm.String": "text",
    "Edm.Decimal": "number",
    "Edm.Double": "number",
    "Edm.Int32": "number",
    "Edm.Int64": "number",
    "Edm.Boolean": "number",
    "Edm.Date": "date",
    "Edm.TimeOfDay": "time",
    "Edm.DateTimeOffset": "timestamp",
    "Edm.Binary": "container",
    "Edm.Stream": "container",
}

REQUEST_TIMEOUT_SECONDS = 60.0

# The server URL is user-supplied, so every request is bounded on time and size. A hostile host
# must not be able to stall a request or return an unbounded body and hold an import worker.
CONNECT_TIMEOUT_SECONDS = 10.0
# The tracked session retries a timed-out GET up to 3 times, so this keeps a server that never
# answers under the pipeline's 5-minute budget per request.
READ_TIMEOUT_SECONDS = 60.0
# READ_TIMEOUT_SECONDS only limits socket inactivity. This is the wall-clock limit for one body.
READ_DEADLINE_SECONDS = 300.0
MAX_RESPONSE_BYTES = 200 * 1024 * 1024
RESPONSE_READ_CHUNK_BYTES = 64 * 1024
# Upper bound on the columns of all tables in one database's `$metadata`, summed over tables.
MAX_DISCOVERED_COLUMNS = 250_000
