import { useValues } from 'kea'
import { router } from 'kea-router'

import { IconArrowLeft } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { summarizeInsightQuery } from 'scenes/insights/summarizeInsight'
import { urls } from 'scenes/urls'

import { cohortsModel } from '~/models/cohortsModel'
import { groupsModel } from '~/models/groupsModel'
import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'

import { mathsLogic } from 'products/product_analytics/frontend/insights/trends/mathsLogic'

export function BackToSource(): JSX.Element | null {
    const { aggregationLabel } = useValues(groupsModel)
    const { cohortsById } = useValues(cohortsModel)
    const { mathDefinitions } = useValues(mathsLogic)

    const { backToSourceQuery } = useValues(dataNodeLogic)
    const quillSurface = useQuillSurface()

    if (!backToSourceQuery) {
        return null
    }

    const insightSummary = summarizeInsightQuery(backToSourceQuery.source, {
        aggregationLabel,
        cohortsById,
        mathDefinitions,
    })
    const summary = `Viewing actors query based on insight: ${insightSummary}`
    const sourceUrl = urls.insightNew({ query: backToSourceQuery })

    if (quillSurface) {
        return (
            <Button variant="primary" tooltip={summary} render={<LinkPrimitive to={sourceUrl} />}>
                <IconArrowLeft />
                View source insight
            </Button>
        )
    }

    return (
        <LemonButton
            tooltip={summary}
            type="primary"
            onClick={() => router.actions.push(sourceUrl)}
            size="small"
            className="mr-2"
        >
            <IconArrowLeft aria-hidden="true" className="size-3 text-tertiary mr-1" /> View source insight
        </LemonButton>
    )
}
