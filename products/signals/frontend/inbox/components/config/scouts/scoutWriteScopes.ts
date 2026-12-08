import { FEATURE_FLAGS, FeatureFlagKey } from 'lib/constants'
import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'

/** One row in the write access picker. `scope` is the string the API stores and the token carries. */
export interface ScoutWriteScopeRow {
    scope: string
    /** Heading the row sits under. Purely a label: the API stores a flat list of scopes. */
    group:
        | 'Analytics'
        | 'Notebooks'
        | 'Monitoring'
        | 'Customer analytics'
        | 'Scouts and skills'
        | 'Data'
        | 'Replay vision'
        | 'Workflows'
        | 'Support'
        | 'Canvases'
        | 'Experiments'
        | 'Data management'
    label: string
    description: string
    /** Flag the product is still released behind. Its MCP tools share it, so a grant without it is inert. */
    featureFlag?: FeatureFlagKey
}

/**
 * The scopes a person may grant one scout, mirroring `SCOUT_GRANTABLE_WRITE_SCOPES` in
 * `posthog/temporal/oauth.py`. A scope the backend drops from the allowlist may still be stored on
 * old configs: the picker shows nothing for it and drops it from the next save, since the API would
 * reject it. A scope added there needs a row added here to be offered. Descriptions say what the
 * scope reaches, because each one covers update and delete of every object of its kind in the
 * project, not only the ones the scout made.
 *
 * Every row is offered whatever a project has set up: the MCP tools behind a grant are gated on the
 * product, so a grant on a project without it is inert, and no row needs the picker to know which
 * products the project has. A row for a product still behind a feature flag is the exception, so the
 * picker does not show an unreleased product.
 */
export const SCOUT_WRITE_SCOPE_ROWS: ScoutWriteScopeRow[] = [
    {
        scope: 'notebook:write',
        group: 'Notebooks',
        label: 'Notebooks',
        description: 'Create, edit, run, and delete notebooks, including ones people made',
    },
    {
        scope: 'dashboard:write',
        group: 'Analytics',
        label: 'Dashboards',
        description: 'Create, update, and delete dashboards and their tiles',
    },
    {
        scope: 'insight:write',
        group: 'Analytics',
        label: 'Insights',
        description: 'Create, update, and delete saved insights',
    },
    {
        scope: 'annotation:write',
        group: 'Analytics',
        label: 'Annotations',
        description: 'Add, edit, and remove annotations, including organization-wide ones shared with other projects',
    },
    {
        scope: 'alert:write',
        group: 'Monitoring',
        label: 'Alerts',
        description:
            'Create, update, and delete insight alerts, and post them to a Slack channel your project has connected',
    },
    {
        scope: 'account_note:write',
        group: 'Customer analytics',
        label: 'Account notes',
        description:
            "Write notes on any account in this project and change their tags. Every note is tagged scout and with this scout's name automatically. Account notes are notebooks too, so Notebooks access also lets a scout edit or trash one",
        featureFlag: FEATURE_FLAGS.CUSTOMER_ANALYTICS_CSP,
    },
    {
        scope: 'feature_request:write',
        group: 'Customer analytics',
        label: 'Feature requests',
        description:
            'Create feature requests, link accounts to any request in this project, and add evidence. Scouts cannot edit, archive, or remove anything',
        featureFlag: FEATURE_FLAGS.CUSTOMER_ANALYTICS_FEATURE_REQUESTS,
    },
    {
        scope: 'customer_task:write',
        group: 'Customer analytics',
        label: 'Customer tasks',
        description:
            'Create tasks, update their status, due date, and assignee, archive them, and restore archived tasks. This includes tasks assigned to other people',
        featureFlag: FEATURE_FLAGS.CUSTOMER_ANALYTICS_CUSTOMER_TASKS,
    },
    {
        scope: 'llm_skill:write',
        group: 'Scouts and skills',
        label: 'Skills',
        description:
            'Create, update, and archive shared skills and their files, including the skills your other scouts run from',
    },
    {
        scope: 'warehouse_view:write',
        group: 'Data',
        label: 'Warehouse views',
        description: 'Create, update, run, materialize, and delete views, and manage data quality checks on them',
    },
    {
        scope: 'warehouse_table:write',
        group: 'Data',
        label: 'Warehouse tables',
        description: 'Create tables, refresh their schema, and manage data quality checks on them',
    },
    {
        scope: 'replay_scanner:write',
        group: 'Replay vision',
        label: 'Replay vision scanners',
        description:
            'Create and update scanners and rate observations. A scanner spends credits as it runs, so a scout has to give any it creates a credit limit. Scouts cannot delete scanners',
    },
    {
        scope: 'hog_flow_proposal:write',
        group: 'Workflows',
        label: 'Workflow suggestions',
        description:
            'Suggest changes to workflows whose owner turned suggestions on. A person approves or rejects each one; the scout cannot publish',
    },
    {
        scope: 'ticket:write',
        group: 'Support',
        label: 'Support tickets',
        description:
            'Update tickets, manage saved views, and add private notes. Scouts cannot send public replies or change existing notes or customer identity fields. Ticket changes can start workflows that message customers',
    },
    {
        scope: 'canvas:write',
        group: 'Canvases',
        label: 'Canvases',
        description:
            'Publish new versions of any canvas in a public space and of canvases you created, and change their layout and state. A scout cannot create a canvas, so create the one it should keep up to date',
    },
    {
        scope: 'experiment:write',
        group: 'Experiments',
        label: 'Experiments',
        description:
            'Create and edit any experiment in the project, and launch, pause, resume, and end it. Launching and pausing change what your users see. Scouts cannot delete experiments, copy them to another project, ship a variant, or change the rollout once an experiment has launched',
    },
    {
        scope: 'event_definition:write',
        group: 'Data management',
        label: 'Event tags',
        description:
            'Add and remove tags on any event definition in the project, including tags people added. Scouts cannot change descriptions, owners, verified or hidden state, or schemas, and cannot create or delete events',
    },
]

/** What every scout can write, whatever its grant. Shown so the picker is the whole picture. */
export const SCOUT_ALWAYS_GRANTED_ROWS: { label: string; description: string }[] = [
    { label: 'Inbox and memory', description: 'Its reports, findings, and shared scout memory' },
]

/**
 * The grant a new scout starts with, mirroring `SCOUT_DEFAULT_WRITE_SCOPES` in
 * `posthog/temporal/oauth.py`. Every scout holds these unless a person turned them off, so they are
 * the norm rather than something to call out.
 */
export const SCOUT_DEFAULT_WRITE_SCOPES: readonly string[] = ['notebook:write']

/** The scopes a scout holds beyond the default grant. */
export function scoutWriteScopesBeyondDefault(scopes: readonly string[] | undefined): string[] {
    return (scopes ?? []).filter((scope) => !SCOUT_DEFAULT_WRITE_SCOPES.includes(scope))
}

/**
 * The rows the picker shows. A hidden row still counts in `offeredScoutWriteScopes`, so a save by
 * someone without the flag keeps a grant a flagged teammate made.
 */
export function filterVisibleScoutWriteScopeRows(featureFlags: FeatureFlagsSet): ScoutWriteScopeRow[] {
    return SCOUT_WRITE_SCOPE_ROWS.filter((row) => !row.featureFlag || !!featureFlags[row.featureFlag])
}

/** Short labels for the scopes a scout holds, for the settings header and the roster row. */
export function scoutWriteScopeLabels(scopes: readonly string[] | undefined): string[] {
    return SCOUT_WRITE_SCOPE_ROWS.filter((row) => scopes?.includes(row.scope)).map((row) => row.label)
}

/** The scopes the picker offers a row for, in row order. Anything else stored on a config is stale. */
export function offeredScoutWriteScopes(scopes: readonly string[]): string[] {
    return SCOUT_WRITE_SCOPE_ROWS.filter((row) => scopes.includes(row.scope)).map((row) => row.scope)
}
