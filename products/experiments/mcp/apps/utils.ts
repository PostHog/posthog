export interface ExperimentVariant {
    key: string
    name?: string
    rollout_percentage?: number
}

export interface ExperimentMetric {
    kind: string
    event?: string
    property?: string
    math?: string
}

export interface ExperimentData {
    id: number
    name: string
    type?: string
    description?: string | null
    feature_flag_key?: string
    start_date?: string | null
    end_date?: string | null
    archived?: boolean
    status?: string | null
    created_at?: string
    updated_at?: string
    feature_flag?: {
        id?: number
        key?: string
        name?: string
        filters?: {
            groups?: { rollout_percentage?: number | null }[]
            multivariate?: {
                variants?: ExperimentVariant[]
            } | null
        } | null
    } | null
    metrics?: ExperimentMetric[]
    metrics_secondary?: ExperimentMetric[]
    filters?: Record<string, unknown>
    conclusion?: string | null
    conclusion_comment?: string | null
    _posthogUrl?: string
}

export type StatusVariant = 'default' | 'info' | 'warning' | 'success' | 'completed'

type Label<V> = { label: string; variant: V }

const DRAFT: Label<StatusVariant> = { label: 'Draft', variant: 'default' }
const RUNNING: Label<StatusVariant> = { label: 'Running', variant: 'success' }
const COMPLETE: Label<StatusVariant> = { label: 'Complete', variant: 'completed' }

const SERVER_STATUSES = new Map<string, Label<StatusVariant>>([
    ['draft', DRAFT],
    ['running', RUNNING],
    ['paused', { label: 'Paused', variant: 'warning' }],
    ['exposure_frozen', { label: 'Exposure frozen', variant: 'info' }],
    ['stopped', COMPLETE],
])

/** Older tool outputs and new server states have no entry, so the dates decide. */
function getStatusFromDates(exp: ExperimentData): Label<StatusVariant> {
    if (!exp.start_date) {
        return DRAFT
    }
    if (exp.end_date) {
        return COMPLETE
    }
    return RUNNING
}

export function getStatus(exp: ExperimentData): Label<StatusVariant> {
    return SERVER_STATUSES.get(exp.status ?? '') ?? getStatusFromDates(exp)
}

export type ConclusionVariant = 'success' | 'destructive' | 'warning' | 'default'

const CONCLUSIONS = new Map<string, Label<ConclusionVariant>>([
    ['won', { label: 'Won', variant: 'success' }],
    ['lost', { label: 'Lost', variant: 'destructive' }],
    ['inconclusive', { label: 'Inconclusive', variant: 'warning' }],
    ['stopped_early', { label: 'Stopped early', variant: 'default' }],
    ['invalid', { label: 'Invalid', variant: 'default' }],
])

export function getConclusion(exp: ExperimentData): Label<ConclusionVariant> {
    const conclusion = exp.conclusion ?? ''
    const known = CONCLUSIONS.get(conclusion)
    if (known) {
        return known
    }
    const spaced = conclusion.replaceAll('_', ' ')
    return { label: spaced.charAt(0).toUpperCase() + spaced.slice(1), variant: 'default' }
}
