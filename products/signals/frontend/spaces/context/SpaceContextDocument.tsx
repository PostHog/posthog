import { IconExternal } from '@posthog/icons'
import { Button, Heading, Text } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { SpaceContextApi } from 'products/signals/frontend/generated/api.schemas'

import type { SpaceId } from '../spaceTypes'
import { spaceNotebookUrl } from '../spaceUrls'
import { captureSpaceContextEditOpened } from './spaceContextAnalytics'
import { SpaceContextDocumentBody } from './SpaceContextDocumentBody'
import { type SpaceContextErrorKind, formatContextEditor } from './spaceContextUtils'

export interface SpaceContextDocumentProps {
    spaceId: SpaceId
    context: SpaceContextApi | null
    loading: boolean
    resolving: boolean
    errorKind: SpaceContextErrorKind | null
    errorMessage: string | null
    onRetry: () => void
}

export function SpaceContextDocument({
    spaceId,
    context,
    loading,
    resolving,
    errorKind,
    errorMessage,
    onRetry,
}: SpaceContextDocumentProps): JSX.Element {
    const showLoading = resolving || (loading && context === null && errorKind === null)
    const editUrl = context?.notebook_short_id ? spaceNotebookUrl(context.notebook_short_id) : null
    const editorName = context ? formatContextEditor(context.updated_by) : null

    return (
        <section className="flex flex-col gap-2" aria-label="Context document" data-attr="inbox-space-context-section">
            <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="flex min-w-0 max-w-full flex-1 flex-col gap-0.5">
                    <Heading size="base" render={<h2 className="m-0" />}>
                        Context document
                    </Heading>
                    {context && editorName && (
                        <Text
                            size="xs"
                            variant="muted"
                            render={
                                <p
                                    className="m-0 flex min-w-0 max-w-full flex-wrap items-center gap-x-1.5 gap-y-0.5"
                                    data-attr="inbox-space-context-meta"
                                />
                            }
                        >
                            <span className="shrink-0">Last edited</span>
                            <TZLabel
                                time={context.updated_at}
                                className="shrink-0 text-xs text-muted-foreground tabular-nums"
                            />
                            <span className="shrink-0" aria-hidden>
                                ·
                            </span>
                            <span className="min-w-0 max-w-full truncate" title={editorName}>
                                {editorName}
                            </span>
                        </Text>
                    )}
                </div>

                {editUrl && context && (
                    <Button
                        variant="outline"
                        nativeButton={false}
                        render={
                            <LinkPrimitive
                                to={editUrl}
                                onClickCapture={() => captureSpaceContextEditOpened(spaceId, context.notebook_short_id)}
                            />
                        }
                        className="shrink-0"
                        data-attr="inbox-space-context-edit"
                    >
                        Edit
                        <IconExternal />
                    </Button>
                )}
            </div>

            <SpaceContextDocumentBody
                spaceId={spaceId}
                context={context}
                editUrl={editUrl}
                loading={loading}
                showLoading={showLoading}
                errorKind={errorKind}
                errorMessage={errorMessage}
                onRetry={onRetry}
            />
        </section>
    )
}
