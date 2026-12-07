import clsx from 'clsx'
import { useActions, useValues } from 'kea'
import { useMemo, useState } from 'react'

import { IconSend } from '@posthog/icons'
import { LemonButton, LemonSearchableSelect, Spinner } from '@posthog/lemon-ui'

import { emailPreviewDocument } from 'lib/components/EmailPreview/emailPreviewDocument'
import { RemoteImagesButton } from 'lib/components/EmailPreview/RemoteImagesButton'

import { createDisabledReason } from './broadcastLifecycle'
import { broadcastPreviewLogic } from './broadcastPreviewLogic'
import { broadcastTestSendLogic } from './broadcastTestSendLogic'
import { broadcastWizardLogic } from './broadcastWizardLogic'
import { SendTestBroadcastModal } from './SendTestBroadcastModal'

function PreviewRow({ label, children }: { label: string; children: React.ReactNode }): JSX.Element {
    return (
        <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
            <span className="w-16 shrink-0 text-xs font-semibold uppercase tracking-wide text-muted">{label}</span>
            <div className="min-w-0 flex-1">{children}</div>
        </div>
    )
}

/**
 * Shows the email as one person in the audience will receive it, with their own property values
 * filled in. Anything the person has no value for stays on screen as `{{ ... }}` rather than
 * rendering blank, so a missing variable is visible before the send rather than after.
 */
export function BroadcastEmailPreview({
    intro = 'Preview and test before this reaches the audience.',
    showTestButton = true,
    onModifyContent,
}: {
    intro?: string
    showTestButton?: boolean
    onModifyContent?: () => void
}): JSX.Element {
    const { email, savingForEmailEditor } = useValues(broadcastWizardLogic)
    const {
        persons,
        personsLoading,
        personsFailed,
        previewPerson,
        previewSubject,
        previewHtml,
        previewText,
        previewTo,
    } = useValues(broadcastPreviewLogic)
    const { selectPerson } = useActions(broadcastPreviewLogic)
    const { setModalOpen } = useActions(broadcastTestSendLogic)

    const hasContent = !!(email.html || email.text)
    // An image URL can carry the person's values, so images load only for the person the viewer loaded them for.
    const [imagesLoadedFor, setImagesLoadedFor] = useState<{ personId: string | null } | null>(null)
    const loadRemote = imagesLoadedFor?.personId === (previewPerson?.id ?? null)
    const previewDocument = useMemo(() => emailPreviewDocument(previewHtml, { loadRemote }), [previewHtml, loadRemote])

    return (
        <div className="flex flex-col gap-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-muted text-xs">{intro}</span>
                {showTestButton ? (
                    <LemonButton
                        type="secondary"
                        size="small"
                        icon={<IconSend />}
                        onClick={() => setModalOpen(true)}
                        disabledReason={createDisabledReason()}
                        data-attr="broadcast-open-test-email"
                    >
                        Send test email
                    </LemonButton>
                ) : null}
            </div>
            <SendTestBroadcastModal />

            <div className="flex flex-col gap-2 rounded border border-border bg-surface-secondary p-3">
                <PreviewRow label="To">
                    {personsLoading ? (
                        <Spinner />
                    ) : persons.length > 0 ? (
                        <div className="flex flex-wrap items-center gap-2">
                            <LemonSearchableSelect
                                value={previewPerson?.id}
                                options={persons.map((person) => ({
                                    value: person.id,
                                    label: person.displayName,
                                }))}
                                onChange={(value) => selectPerson(value ?? null)}
                                searchPlaceholder="Find a person..."
                                size="small"
                                data-attr="broadcast-preview-person"
                            />
                            {previewTo && previewTo !== previewPerson?.displayName && (
                                <span className="text-muted text-xs">{previewTo}</span>
                            )}
                        </div>
                    ) : personsFailed ? (
                        <span className="text-warning">
                            Couldn't load anyone to preview against, so variables stay unfilled below.
                        </span>
                    ) : (
                        <span className="text-muted">
                            No one matches this audience yet, so variables stay unfilled below.
                        </span>
                    )}
                </PreviewRow>

                <PreviewRow label="Subject">
                    {previewSubject || <span className="text-muted">No subject</span>}
                </PreviewRow>
                {email.html ? (
                    <PreviewRow label="Images">
                        <RemoteImagesButton
                            loadRemote={loadRemote}
                            onChange={(load) =>
                                setImagesLoadedFor(load ? { personId: previewPerson?.id ?? null } : null)
                            }
                            dataAttr="broadcast-preview-load-images"
                        />
                    </PreviewRow>
                ) : null}
            </div>

            {hasContent ? (
                <div className="group/email-preview relative">
                    {email.html ? (
                        <iframe
                            srcDoc={previewDocument}
                            sandbox=""
                            referrerPolicy="no-referrer"
                            title="Email preview"
                            className="block h-96 w-full rounded border border-border bg-white"
                        />
                    ) : (
                        <div className="text-muted max-h-96 overflow-y-auto whitespace-pre-wrap text-sm">
                            {previewText}
                        </div>
                    )}
                    {onModifyContent ? (
                        <div
                            className={clsx(
                                'pointer-events-none absolute inset-0 flex items-center justify-center p-2 transition-opacity focus-within:opacity-100 group-hover/email-preview:opacity-100',
                                savingForEmailEditor ? 'opacity-100' : 'opacity-0'
                            )}
                        >
                            <div className="absolute inset-0 rounded bg-surface-primary opacity-50" />
                            <LemonButton
                                type="primary"
                                size="small"
                                className="pointer-events-auto"
                                onClick={onModifyContent}
                                loading={savingForEmailEditor}
                                data-attr="broadcast-review-modify-content"
                            >
                                Click to modify content
                            </LemonButton>
                        </div>
                    ) : null}
                </div>
            ) : (
                <span className="text-muted">No content yet</span>
            )}

            {previewPerson && (
                <span className="text-xs text-muted">
                    Values come from {previewPerson.displayName}. Anything still shown as a variable is not set for
                    them, and sends as blank text.
                </span>
            )}
        </div>
    )
}
