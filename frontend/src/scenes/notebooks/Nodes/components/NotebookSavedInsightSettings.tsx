import { Button, Heading, Text } from '@posthog/quill'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { urls } from 'scenes/urls'

import { InsightShortId } from '~/types'

const TITLE = 'Insight created outside of this notebook'
const DESCRIPTION =
    'Changes made to the original insight will be reflected in the notebook. Or you can detach from the insight to make changes independently in the notebook.'

/** Settings panel of a notebook node that shows a saved insight: edit the original or detach a copy. */
export function NotebookSavedInsightSettings({
    shortId,
    onDetach,
}: {
    shortId: InsightShortId
    onDetach: () => void
}): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return (
            <div data-quill className="flex flex-col gap-2 p-3">
                <Heading size="sm" render={<h4 className="m-0" />}>
                    {TITLE}
                </Heading>
                <Text size="xs" variant="muted" className="m-0">
                    {DESCRIPTION}
                </Text>
                <div className="flex flex-wrap gap-2">
                    <Button variant="outline" render={<LinkPrimitive to={urls.insightEdit(shortId)} />}>
                        Edit the insight
                    </Button>
                    <Button variant="outline" onClick={onDetach}>
                        Detach from insight
                    </Button>
                </div>
            </div>
        )
    }

    return (
        <div className="p-3 deprecated-space-y-2">
            <div className="text-lg font-semibold">{TITLE}</div>
            <div>{DESCRIPTION}</div>

            <div className="deprecated-space-y-2">
                <LemonButton
                    center={true}
                    type="secondary"
                    fullWidth
                    className="flex flex-1"
                    to={urls.insightEdit(shortId)}
                >
                    Edit the insight
                </LemonButton>
                <LemonButton center={true} fullWidth type="secondary" className="flex flex-1" onClick={onDetach}>
                    Detach from insight
                </LemonButton>
            </div>
        </div>
    )
}
