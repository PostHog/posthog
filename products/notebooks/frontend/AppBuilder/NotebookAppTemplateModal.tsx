import posthog from 'posthog-js'
import { useState } from 'react'

import { IconChevronRight } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonModal } from '@posthog/lemon-ui'

import type { NotebookBlockNode } from 'lib/components/MarkdownNotebook/types'

import { ANALYSIS_TEMPLATES, type AnalysisTemplateKind, type AnalysisTemplateOptions } from './analysisTemplates'
import type { LaunchReviewSources } from './launchReview'
import { NotebookAnalysisTemplateForm } from './NotebookAnalysisTemplateForm'
import { NotebookLaunchReviewForm } from './NotebookLaunchReviewForm'

export function NotebookAppTemplateModal({
    shortId,
    cells,
    saving,
    error,
    onSubmit,
    onAnalysisSubmit,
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
    onAnalysisSubmit: (sources: AnalysisTemplateOptions) => Promise<string | null>
    onBlankSlate: () => void
    emptyApp: boolean
    showBlankSlate?: boolean
    onClose: () => void
}): JSX.Element {
    const [analysis, setAnalysis] = useState<AnalysisTemplateKind | null>(null)
    const [configuringReview, setConfiguringReview] = useState(false)
    return (
        <LemonModal simple onClose={onClose} closable={!saving}>
            <LemonModal.Header>
                <h3>
                    {analysis
                        ? ANALYSIS_TEMPLATES[analysis].title
                        : configuringReview
                          ? 'Feature launch review'
                          : 'Choose a template'}
                </h3>
            </LemonModal.Header>
            {analysis ? (
                <NotebookAnalysisTemplateForm
                    onSubmit={onAnalysisSubmit}
                    kind={analysis}
                    saving={saving}
                    onClose={onClose}
                />
            ) : configuringReview ? (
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
                                    Describe your app and generate its first version.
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
                    {(Object.keys(ANALYSIS_TEMPLATES) as AnalysisTemplateKind[]).map((kind) => (
                        <LemonButton
                            key={kind}
                            type="secondary"
                            fullWidth
                            disabledReason={saving ? 'Creating your app.' : undefined}
                            sideIcon={<IconChevronRight />}
                            onClick={() => {
                                setAnalysis(kind)
                                posthog.capture('notebook app template started', {
                                    short_id: shortId,
                                    template: kind,
                                })
                            }}
                        >
                            <span className="flex flex-col gap-1 py-1">
                                <strong>{ANALYSIS_TEMPLATES[kind].title}</strong>
                                <span className="font-normal text-secondary">
                                    {ANALYSIS_TEMPLATES[kind].description}
                                </span>
                            </span>
                        </LemonButton>
                    ))}
                </LemonModal.Content>
            )}
        </LemonModal>
    )
}
