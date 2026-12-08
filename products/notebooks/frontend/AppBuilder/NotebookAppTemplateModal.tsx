import { useValues } from 'kea'
import posthog from 'posthog-js'
import { useState } from 'react'

import { IconChevronRight } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonModal } from '@posthog/lemon-ui'

import type { NotebookBlockNode } from 'lib/components/MarkdownNotebook/types'

import { aiConsentLogic } from '~/layout/ai/aiConsentLogic'

import type { LaunchReviewSources } from './launchReview'
import { NotebookLaunchReviewForm } from './NotebookLaunchReviewForm'

export function NotebookAppTemplateModal({
    shortId,
    cells,
    saving,
    error,
    onSubmit,
    onBlankSlate,
    emptyApp,
    showBlankSlate = false,
    onClose,
}: {
    shortId?: string
    cells: NotebookBlockNode[]
    saving: boolean
    error?: string | null
    onSubmit: (sources: LaunchReviewSources) => Promise<string | null>
    onBlankSlate: () => void
    emptyApp: boolean
    showBlankSlate?: boolean
    onClose: () => void
}): JSX.Element {
    const [configuringReview, setConfiguringReview] = useState(false)
    const { dataProcessingAccepted } = useValues(aiConsentLogic)
    return (
        <LemonModal simple onClose={onClose} closable={!saving}>
            <LemonModal.Header>
                <h3>{configuringReview ? 'Feature launch review' : 'Choose a template'}</h3>
            </LemonModal.Header>
            {configuringReview ? (
                <NotebookLaunchReviewForm
                    cells={cells}
                    onSubmit={onSubmit}
                    emptyApp={emptyApp}
                    replaceLayout={showBlankSlate}
                    saving={saving}
                    onClose={onClose}
                />
            ) : (
                <LemonModal.Content className="flex flex-col gap-3">
                    {error && <LemonBanner type="error">{error}</LemonBanner>}
                    {showBlankSlate && (
                        <LemonButton
                            type="secondary"
                            fullWidth
                            loading={saving}
                            sideIcon={<IconChevronRight />}
                            data-attr="notebook-app-blank-slate"
                            onClick={() => {
                                posthog.capture('notebook app blank slate selected', { short_id: shortId })
                                onBlankSlate()
                            }}
                        >
                            <span className="flex flex-col gap-1 py-1">
                                <strong>Blank slate</strong>
                                <span className="font-normal text-secondary">
                                    {dataProcessingAccepted
                                        ? 'Describe your app and generate its first version.'
                                        : 'Arrange notebook cells into cards and tabs.'}
                                </span>
                            </span>
                        </LemonButton>
                    )}
                    <LemonButton
                        type="secondary"
                        fullWidth
                        disabledReason={saving ? 'Creating your app.' : undefined}
                        aria-label="Feature launch review"
                        aria-describedby="notebook-launch-review-description"
                        sideIcon={<IconChevronRight />}
                        data-attr="notebook-launch-review-start"
                        onClick={() => {
                            setConfiguringReview(true)
                            posthog.capture('notebook app launch review started', { short_id: shortId })
                        }}
                    >
                        <span className="flex flex-col gap-1 py-1">
                            <strong>Feature launch review</strong>
                            <span className="font-normal text-secondary" id="notebook-launch-review-description">
                                Find where people drop off for a selected flag value, then watch their recordings.
                            </span>
                        </span>
                    </LemonButton>
                </LemonModal.Content>
            )}
        </LemonModal>
    )
}
