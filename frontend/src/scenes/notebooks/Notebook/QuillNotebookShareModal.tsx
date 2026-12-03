import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { IconCopy, IconOpenSidebar } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Heading,
    Separator,
    Text,
} from '@posthog/quill'

import { SharingModalContent } from 'lib/components/Sharing/SharingModal'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { captureAccessControlEvent } from 'lib/utils/accessControlUtils'
import { copyToClipboard } from 'lib/utils/copyToClipboard'

import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { AccessControlResourceType, SidePanelTab } from '~/types'

import { notebookLogic } from './notebookLogic'
import { getNotebookShareUrl, trackNotebookSharingInterest } from './notebookShare'
import type { NotebookShareModalProps } from './NotebookShareModal'

function ShareSection({ title, children }: { title: string; children: React.ReactNode }): JSX.Element {
    return (
        <section className="flex flex-col gap-2">
            <Heading size="sm" render={<h3 className="m-0" />}>
                {title}
            </Heading>
            {children}
        </section>
    )
}

export function QuillNotebookShareModal({ shortId }: NotebookShareModalProps): JSX.Element {
    const { isLocalOnly, isShareModalOpen } = useValues(notebookLogic({ shortId }))
    const { closeShareModal } = useActions(notebookLogic({ shortId }))
    const { openSidePanel } = useActions(sidePanelStateLogic)
    const externalSharingEnabled = useFeatureFlag('NOTEBOOK_SHARING')
    const [interestTracked, setInterestTracked] = useState(false)

    const notebookUrl = getNotebookShareUrl(shortId)

    return (
        <Credenza
            open={isShareModalOpen}
            onOpenChange={(open) => {
                if (!open) {
                    closeShareModal()
                }
            }}
        >
            <CredenzaContent className="sm:max-w-160">
                <CredenzaHeader>
                    <CredenzaTitle>Share notebook</CredenzaTitle>
                </CredenzaHeader>
                <CredenzaBody viewportClassName="flex flex-col gap-4">
                    <ShareSection title="Access control">
                        <div>
                            <Button
                                variant="outline"
                                onClick={() => {
                                    captureAccessControlEvent('access control popout cta clicked', {
                                        resourceType: AccessControlResourceType.Notebook,
                                    })
                                    openSidePanel(SidePanelTab.AccessControl)
                                    closeShareModal()
                                }}
                            >
                                <IconOpenSidebar />
                                Open access control
                            </Button>
                        </div>
                    </ShareSection>
                    <Separator />
                    <ShareSection title="Internal link">
                        {!isLocalOnly ? (
                            <>
                                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                                    Click the button below to copy a direct link to this notebook. Make sure the person
                                    you share it with has access to this PostHog project.
                                </Text>
                                <Button
                                    variant="outline"
                                    className="w-full min-w-0"
                                    onClick={() => void copyToClipboard(notebookUrl, 'notebook link')}
                                    title={notebookUrl}
                                >
                                    <span className="min-w-0 flex-1 truncate text-start">{notebookUrl}</span>
                                    <IconCopy />
                                </Button>
                            </>
                        ) : (
                            <Callout tone="info">
                                <CalloutContent>
                                    <CalloutDescription>
                                        This notebook cannot be shared directly with others as it is only visible to
                                        you.
                                    </CalloutDescription>
                                </CalloutContent>
                            </Callout>
                        )}
                    </ShareSection>
                    {!isLocalOnly && <Separator />}
                    {!isLocalOnly &&
                        (externalSharingEnabled ? (
                            <SharingModalContent notebookShortId={shortId} />
                        ) : (
                            <ShareSection title="External sharing">
                                <Callout tone="warning">
                                    <CalloutContent>
                                        <CalloutDescription>
                                            We don't currently support sharing notebooks externally, but it's on our
                                            roadmap!
                                        </CalloutDescription>
                                    </CalloutContent>
                                    <CalloutActions>
                                        <Button
                                            variant="outline"
                                            disabledReason={interestTracked ? 'Thanks for letting us know' : undefined}
                                            onClick={() => {
                                                trackNotebookSharingInterest(notebookUrl)
                                                setInterestTracked(true)
                                            }}
                                        >
                                            {interestTracked ? 'Thanks!' : 'I would like this!'}
                                        </Button>
                                    </CalloutActions>
                                </Callout>
                            </ShareSection>
                        ))}
                </CredenzaBody>
                <CredenzaFooter>
                    <Button variant="primary" onClick={() => closeShareModal()}>
                        Done
                    </Button>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    )
}
