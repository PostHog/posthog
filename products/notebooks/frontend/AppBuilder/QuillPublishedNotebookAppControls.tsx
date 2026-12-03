import { Button, Switch, Text } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import type { NotebookAppReleaseApi } from '../generated/api.schemas'

export function QuillPublishedNotebookAppControls({
    shortId,
    release,
    isDraft,
    canOpenBuilder,
    updatedAt,
    hasVariables,
    canRefresh,
    auto,
    busy,
    dirty,
    setAuto,
    onRefresh,
    onCopyViewLink,
    onOpenSavedViews,
}: {
    shortId: string
    release: NotebookAppReleaseApi
    isDraft: boolean
    canOpenBuilder: boolean
    updatedAt: string | undefined
    hasVariables: boolean
    canRefresh: boolean
    auto: boolean
    busy: boolean
    dirty: boolean
    setAuto: (auto: boolean) => void
    onRefresh: () => void
    onCopyViewLink: () => void
    onOpenSavedViews: () => void
}): JSX.Element {
    return (
        <div data-quill className="flex flex-wrap items-center gap-3">
            {isDraft ? (
                <Text size="xs" variant="muted">
                    Preview filters apply only to this session.
                </Text>
            ) : (
                <>
                    <Text size="xs" variant="muted" render={<span />}>
                        {release.published_at ? (
                            <>
                                <span>Published </span>
                                <TZLabel time={release.published_at} />
                            </>
                        ) : (
                            'Published app'
                        )}
                    </Text>
                    <Button variant="outline" render={<LinkPrimitive to={urls.notebook(shortId)} />}>
                        Open notebook
                    </Button>
                    {canOpenBuilder && (
                        <Button
                            variant="outline"
                            render={<LinkPrimitive to={urls.notebook(shortId) + '?view=builder'} />}
                        >
                            App builder
                        </Button>
                    )}
                    <Button
                        variant="outline"
                        disabledReason={dirty ? 'Apply your filters before copying this view.' : undefined}
                        onClick={onCopyViewLink}
                    >
                        Copy view link
                    </Button>
                    <Button variant="outline" onClick={onOpenSavedViews}>
                        Saved views…
                    </Button>
                </>
            )}
            {updatedAt ? (
                <Text size="xs" role="status" render={<span />}>
                    <span>Results updated </span>
                    <TZLabel time={updatedAt} />
                </Text>
            ) : release.results_as_of ? (
                <Text size="xs" variant="muted" render={<span />}>
                    <span>Oldest published result ran </span>
                    <TZLabel time={release.results_as_of} />
                </Text>
            ) : null}
            {hasVariables && (
                <Switch checked={auto} onCheckedChange={setAuto}>
                    Auto-update results
                </Switch>
            )}
            {canRefresh && (
                <Button variant="outline" loading={busy} onClick={onRefresh}>
                    {dirty ? 'Apply filters' : 'Refresh results'}
                </Button>
            )}
            {dirty && (
                <Text size="xs" role="status">
                    Filters pending
                </Text>
            )}
        </div>
    )
}
