import { dayjs } from 'lib/dayjs'
import { LemonTable } from 'lib/lemon-ui/LemonTable'

import { ErrorTrendApi, type ErrorListItemApi, TraceMetricChangeToneApi } from '../../../generated/api.schemas'
import type { CellLoads } from '../../shared/cellLoads'
import { SetupState } from '../../shared/components/SetupState'
import type { FirstSeen } from '../../shared/firstSeen'
import { errorsTableColumns } from './ErrorsTableColumns'

const ERRORS_DOCS_URL = 'https://posthog.com/docs/ai-observability/errors'

export interface ErrorsSetupStateProps {
    tracesHref: string
    'data-attr': string
}

function exampleError(
    key: string,
    message: string,
    occurrences: number,
    hoursAgo: number,
    series: number[]
): ErrorListItemApi {
    return {
        key,
        message,
        occurrences,
        changeLabel: null,
        changeTone: TraceMetricChangeToneApi.Neutral,
        trend: ErrorTrendApi.Steady,
        traces: Math.round(occurrences * 0.8),
        users: Math.round(occurrences * 0.3),
        models: ['gpt-4o'],
        lastSeen: dayjs().subtract(hoursAgo, 'hour').toISOString(),
        series,
    }
}

function exampleErrors(): ErrorListItemApi[] {
    return [
        exampleError('example-rate-limit', 'RateLimitError: 429 Too Many Requests', 182, 1, [20, 24, 30, 26, 34, 28]),
        exampleError(
            'example-timeout',
            'TimeoutError: search_files took longer than 60s',
            64,
            3,
            [8, 12, 10, 9, 14, 11]
        ),
        exampleError(
            'example-json',
            'ValidationError: share_folder arguments are not valid JSON',
            31,
            5,
            [4, 6, 5, 7, 5, 4]
        ),
        exampleError(
            'example-restore',
            'ToolError: restore_from_trash found no burrow_plan.pdf',
            12,
            9,
            [1, 2, 3, 2, 2, 2]
        ),
    ]
}

function exampleFirstSeen(errors: ErrorListItemApi[]): CellLoads<FirstSeen> {
    return new Map(
        errors.map((error) => [
            error.key,
            {
                status: 'ready',
                value: { firstSeen: dayjs().subtract(20, 'day').toISOString(), checkedFrom: '', isNew: false },
            },
        ])
    )
}

export function ErrorsSetupState({ tracesHref, 'data-attr': dataAttr }: ErrorsSetupStateProps): JSX.Element {
    const errors = exampleErrors()
    const columns = errorsTableColumns({
        maxOccurrences: Math.max(...errors.map((error) => error.occurrences)),
        order: null,
        onOrder: () => {},
        onOpen: () => {},
        firstSeen: exampleFirstSeen(errors),
        lastBucketPartial: false,
        timezone: 'UTC',
        'data-attr': `${dataAttr}-setup-example`,
    })
    return (
        <SetupState
            title="See which AI calls fail"
            description={
                <>
                    Your errors show here once your AI events report failed calls. PostHog's SDK wrappers mark a failed
                    LLM call as an error for you. If you capture events yourself, set <code>$ai_is_error</code> to true
                    and <code>$ai_error</code> to the error message.
                </>
            }
            primaryAction={{
                label: 'Read the docs',
                to: ERRORS_DOCS_URL,
                targetBlank: true,
                'data-attr': `${dataAttr}-setup-docs`,
            }}
            secondaryAction={{
                label: 'View traces instead',
                to: tracesHref,
                'data-attr': `${dataAttr}-setup-traces`,
            }}
            example={<LemonTable columns={columns} dataSource={errors} rowKey="key" size="small" />}
        />
    )
}
