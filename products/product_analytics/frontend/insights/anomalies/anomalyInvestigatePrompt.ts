import type { AttachedContextItem } from '~/layout/ai/attachedContext'
import { InsightShortId } from '~/types'

import { wrapWithPosthogContext } from 'products/posthog_ai/frontend/api/launch'
import type { AnomalySeriesApi } from 'products/signals/frontend/generated/api.schemas'

const INVESTIGATE_METRIC_SKILL = 'investigate-metric'
const ANOMALY_SERIES_TYPE = 'anomaly_series'

// The backend rejects a text attachment longer than 4096 characters (MAX_TEXT_LENGTH in
// products/posthog_ai/backend/context_wrapper.py) and fails the whole send. The flagged points hold at most 5
// judge reasons, so these caps keep the series item under that limit for any row.
const MAX_LABEL_LENGTH = 200
const MAX_REASON_LENGTH = 400

export const ANOMALY_INVESTIGATE_PROMPT = 'Find out why this series was flagged as an anomaly.'

// Our own static text only. Never interpolate an insight name, a series label or a judge reason into this item,
// because the agent follows the trusted block. The row travels separately as the untrusted anomaly_series item.
const ANOMALY_INVESTIGATE_INSTRUCTIONS: AttachedContextItem = {
    type: 'instructions',
    hidden: true,
    value:
        `Load the ${INVESTIGATE_METRIC_SKILL} skill and follow it to explain the anomaly that the ` +
        `${ANOMALY_SERIES_TYPE} item describes. Its insight is the insight item. Read the scored history of the ` +
        'insight as the skill describes for scored anomalies. The flagged points and the AI judge kind and reason ' +
        'are hints for where to look, not a verdict. Look for code and configuration changes in the window as the ' +
        'skill describes. Use a repository when this run has one, and say so when no code context is available. ' +
        'End with a chart explanation or a written answer, also when the cause is a scoring artifact.',
}

const INVESTIGATE_METRIC_SKILL_ITEM: AttachedContextItem = {
    type: 'skill',
    key: INVESTIGATE_METRIC_SKILL,
    label: 'Investigate metric skill',
}

function capped(value: string | null, maxLength: number): string | null {
    return value === null ? null : value.slice(0, maxLength)
}

function anomalySeriesValue(series: AnomalySeriesApi, shortId: InsightShortId): string {
    return JSON.stringify({
        insight_id: series.insight_id,
        insight_short_id: shortId,
        series_key: capped(series.series_key, MAX_LABEL_LENGTH),
        series_label: capped(series.series_label, MAX_LABEL_LENGTH),
        breakdown_value: capped(series.breakdown_value, MAX_LABEL_LENGTH),
        interval: series.interval,
        flagged_points: series.flagged_points.map((point) => ({
            bucket_start: point.bucket_start,
            value: point.value,
            anomaly_kind: point.anomaly_kind,
            anomaly_reason: capped(point.anomaly_reason, MAX_REASON_LENGTH),
        })),
    })
}

/** The instruction stays trusted text. The insight name, labels and judge reasons travel as untrusted data. */
export function anomalyInvestigateContextItems(
    series: AnomalySeriesApi,
    shortId: InsightShortId
): AttachedContextItem[] {
    return [
        INVESTIGATE_METRIC_SKILL_ITEM,
        ANOMALY_INVESTIGATE_INSTRUCTIONS,
        { type: 'insight', key: shortId, label: capped(series.insight_name, MAX_LABEL_LENGTH) ?? undefined },
        { type: ANOMALY_SERIES_TYPE, hidden: true, value: anomalySeriesValue(series, shortId) },
    ]
}

/** One message for the PostHog AI views that take a plain prompt and no context items. */
export function anomalyInvestigateMessage(contextItems: AttachedContextItem[]): string {
    return wrapWithPosthogContext(ANOMALY_INVESTIGATE_PROMPT, contextItems)
}
