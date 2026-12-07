import { IntervalType } from '~/types'

const REQUEST_METHOD = "upper(coalesce(toString(properties.$request_method), ''))"
const REQUEST_PATH = "coalesce(toString(properties.$request_path), '')"
// Flask reports the matched URL rule, such as /orders/<int:order_id>. Django and ASGI report only the
// concrete path, so their routes are rebuilt from it below.
const REQUEST_ROUTE = "coalesce(toString(properties.$request_route), '')"
const HAS_REQUEST = `${REQUEST_PATH} != ''`

// A path segment made only of digits, a UUID, or a long hex token is an identifier, not part of the
// route. Folding those into ":id" turns /orders/123/ and /orders/456/ into one endpoint, so the
// grouping counts endpoints rather than individual records.
const ID_SEGMENT =
    "match(segment, '^[0-9]+$') OR match(segment, '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$') OR match(segment, '^[0-9a-fA-F]{16,}$')"
const NORMALIZED_PATH = `arrayStringConcat(arrayMap(segment -> if(${ID_SEGMENT}, ':id', segment), splitByChar('/', ${REQUEST_PATH})), '/')`
const ENDPOINT_ROUTE = `if(${REQUEST_ROUTE} != '', ${REQUEST_ROUTE}, ${NORMALIZED_PATH})`
const ROUTE_FROM_TEMPLATE = `${REQUEST_ROUTE} != ''`

const EXCEPTION_TYPE = "coalesce(toString(properties.$exception_types[1]), '')"

// Same reasoning as the bucket expression in ../queries.ts: a typed DateTime comes back with the
// project's offset attached and the client would shift it off the bucket keys it joins against.
function bucketExpr(interval: IntervalType): string {
    return `toString(dateTrunc('${interval}', timestamp))`
}

export function buildEndpointSummaryQuery(currentStart: string, timezone: string, maxRows: number): string {
    const current = `timestamp >= toDateTime('${currentStart}', '${timezone}')`
    return `
        SELECT
            ${REQUEST_METHOD} AS method,
            ${ENDPOINT_ROUTE} AS route,
            max(${ROUTE_FROM_TEMPLATE}) AS from_template,
            countIf(${current}) AS exceptions,
            countIf(NOT (${current})) AS previous_exceptions,
            uniqIf(person_id, ${current}) AS affected_users,
            uniqIf(issue_id, ${current}) AS issues,
            topKIf(1)(${EXCEPTION_TYPE}, ${current})[1] AS top_exception_type
        FROM events
        WHERE event = '$exception' AND ${HAS_REQUEST} AND {filters}
        GROUP BY method, route
        HAVING exceptions > 0
        ORDER BY exceptions DESC
        LIMIT ${maxRows}
    `
}

export function buildEndpointSeriesQuery(interval: IntervalType, maxRows: number): string {
    return `
        SELECT
            method,
            route,
            groupArray(tuple(bucket, occurrences)) AS series
        FROM (
            SELECT
                ${bucketExpr(interval)} AS bucket,
                ${REQUEST_METHOD} AS method,
                ${ENDPOINT_ROUTE} AS route,
                count() AS occurrences
            FROM events
            WHERE event = '$exception' AND ${HAS_REQUEST} AND {filters}
            GROUP BY bucket, method, route
        )
        GROUP BY method, route
        ORDER BY sum(occurrences) DESC
        LIMIT ${maxRows}
    `
}
