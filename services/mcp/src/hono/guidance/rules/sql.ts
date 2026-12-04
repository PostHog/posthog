import type { GuidanceRule } from '../rule-schema'

export const MCP_GUIDANCE_REPLAY_VISION_FLAG = 'mcp-guidance-replay-vision'
export const MCP_GUIDANCE_SQL_SCHEMA_FLAG = 'mcp-guidance-sql-schema'
export const MCP_GUIDANCE_SQL_TYPED_RUNNER_FLAG = 'mcp-guidance-sql-typed-runner'

const TYPED_RUNNER_KINDS = [
    'TrendsQuery',
    'FunnelsQuery',
    'RetentionQuery',
    'StickinessQuery',
    'PathsQuery',
    'LifecycleQuery',
]

function typedRunnerSentence(trendsTool: string | undefined, funnelTool: string | undefined): string {
    return trendsTool === funnelTool
        ? `Before you report these numbers, run the same calculation with \`${trendsTool}\` as a \`TrendsQuery\`, or as a \`FunnelsQuery\` for conversion between steps, and report that result.`
        : `Before you report these numbers, run the same calculation with \`${trendsTool}\`, or with \`${funnelTool}\` for conversion between steps, and report that result.`
}

// A query with any of these constructs needs SQL, so the typed-runner hint stays silent. A first or
// last timestamp grouped by event is an event inventory, which `read-data-schema` answers. The scans
// after `max(timestamp` and `GROUP BY` are bounded, because an unbounded scan takes quadratic time.
const SQL_ONLY_CONSTRUCTS = [
    String.raw`\b(JOIN|WITH|OVER|UNION|HAVING)\b`,
    String.raw`\bFROM\s+events\b(?:\s+(?:AS\s+)?\w+)?\s*,`,
    String.raw`\bsystem\.`,
    String.raw`\(\s*SELECT\b`,
    String.raw`\barray\w*\s*\(`,
    String.raw`\b(groupArray|groupUniqArray|argMax|argMin|dateDiff|date_diff)\w*\s*\(`,
    String.raw`\b(max|min)(If)?\s*\(\s*(\w+\.)?timestamp\b(?![\s\S]{0,1000}\bGROUP\s+BY\s+event\b)`,
    String.raw`\bGROUP\s+BY\b(?:(?!\b(ORDER|LIMIT)\b)[\s\S]){0,300}?\b(person_id|distinct_id|session_id)\b`,
    String.raw`(\bSELECT\b|,)\s*(DISTINCT\s+)?(\w+\.)*\$?(person_id|distinct_id|session_id)\b\s*(AS\s+\w+\s*)?(,|\bFROM\b)`,
]
const SIMPLE_EVENTS_AGGREGATE = new RegExp(
    String.raw`^(?![\s\S]*(${SQL_ONLY_CONSTRUCTS.join('|')}))(?=[\s\S]*\bFROM\s+events\b)(?=[\s\S]*\b(count|uniq)\w*\s*\()`,
    'i'
)
const rules: GuidanceRule[] = [
    {
        id: 'replay-sql-to-vision',
        flag: MCP_GUIDANCE_REPLAY_VISION_FLAG,
        trigger: {
            tool: 'execute-sql',
            argPath: 'query',
            argPattern: /\b(raw_)?session_replay_events\b|\bconsole_logs_log_entries\b|\bsystem\.session_recordings\b/i,
            outcome: 'any',
            presets: ['user'],
        },
        threshold: 2,
        maxPerSession: 1,
        suppressIfCalled: ['vision-*', 'inline-scan'],
        requiresTool: [
            'vision-scanners-inline-scan',
            'vision-requests-create',
            'vision-requests-get',
            'vision-observations-search',
        ],
        requiresAiConsent: true,
        text: [
            'SQL over session replay tables returns recording metadata (duration, event counts, URLs), not what happened in the session.',
            'To answer a question about what users did or saw, Replay Vision can watch the recordings for you:',
            'call `vision-scanners-inline-scan` with `session_ids` and either `built_in: "summarize_recording"` for a',
            'general summary or a `prompt` for a specific question, for sessions you already have,',
            'or `vision-requests-create` for up to 200 sessions and poll `vision-requests-get` for the results.',
            '`vision-observations-search` finds observations from earlier scans by meaning.',
            'Keep using SQL when the user only needs recording metadata.',
        ].join(' '),
    },
    {
        id: 'sql-failures-to-schema',
        flag: MCP_GUIDANCE_SQL_SCHEMA_FLAG,
        trigger: {
            tool: 'execute-sql',
            outcome: 'error',
            presets: ['user', 'scout'],
        },
        threshold: 3,
        maxPerSession: 1,
        suppressIfCalled: ['read-data-schema'],
        requiresTool: ['read-data-schema'],
        text: [
            'Three SQL queries in this session have failed.',
            'Before another attempt, check the schema: query `system.information_schema.tables` and',
            '`system.information_schema.columns` for table and column names, or call `read-data-schema` for',
            'event and property names. Then rewrite the query against that schema.',
        ].join(' '),
    },
    {
        id: 'sql-aggregate-to-typed-runner',
        flag: MCP_GUIDANCE_SQL_TYPED_RUNNER_FLAG,
        trigger: {
            tool: 'execute-sql',
            argPath: 'query',
            argPattern: SIMPLE_EVENTS_AGGREGATE,
            argMaxLength: 4000,
            // A direct warehouse connection has its own `events` table, which typed runners cannot query.
            excludeArgs: ['connectionId'],
            outcome: 'success',
            presets: ['user'],
        },
        threshold: 1,
        maxPerSession: 1,
        suppressIfCalled: [],
        suppressIfQueryKindCalled: TYPED_RUNNER_KINDS,
        requiresTool: ['read-data-schema'],
        requiresQueryKind: ['TrendsQuery', 'FunnelsQuery'],
        text: (_call, queryTools) =>
            [
                'This SQL is a simple aggregate over events.',
                typedRunnerSentence(queryTools.TrendsQuery, queryTools.FunnelsQuery),
                "The typed runner applies the project's default test account filter, which raw SQL does not apply,",
                'so the numbers can differ.',
                'Keep this SQL only when the user asked for SQL or the runners cannot express the calculation.',
                'To only check that an event or property exists, use `read-data-schema`.',
            ].join(' '),
    },
]

export default rules
