import posthog from 'posthog-js'
import { useEffect, useState } from 'react'

import { IconCopy, IconDownload } from '@posthog/icons'

import { CodeSnippet, Language } from '~/lib/components/CodeSnippet/CodeSnippet'
import { LemonBanner } from '~/lib/lemon-ui/LemonBanner'
import { LemonButton } from '~/lib/lemon-ui/LemonButton'
import { LemonModal } from '~/lib/lemon-ui/LemonModal'
import { LemonSkeleton } from '~/lib/lemon-ui/LemonSkeleton'
import { LemonTabs } from '~/lib/lemon-ui/LemonTabs'
import { Link } from '~/lib/lemon-ui/Link'
import { copyToClipboard } from '~/lib/utils/copyToClipboard'
import { midEllipsis, pluralize } from '~/lib/utils/strings'

import { TerraformLockToggle } from './TerraformLockToggle'
import {
    TerraformExportResource,
    TerraformExportResult,
    TerraformExportState,
    useTerraformDownload,
    useTerraformExport,
} from './useTerraformExport'

export type { TerraformExportResource }

interface TerraformExportModalProps {
    isOpen: boolean
    onClose: () => void
    resource: TerraformExportResource
    'data-attr'?: string
}

export function getBaseName(resource: TerraformExportResource): string {
    if (resource.type === 'dashboard') {
        return resource.data.name || `dashboard_${resource.data.id}`
    }
    if (resource.type === 'access_control') {
        return `access_control_project_${resource.data.projectId}`
    }
    return resource.data.name || resource.data.derived_name || 'insight'
}

type DescriptionLink = (props: { to: string; children: React.ReactNode }) => JSX.Element

function LemonDescriptionLink({ to, children }: { to: string; children: React.ReactNode }): JSX.Element {
    return (
        <Link to={to} target="_blank">
            {children}
        </Link>
    )
}

export function getDescription(
    resource: TerraformExportResource,
    result: TerraformExportResult | null,
    DescriptionLink: DescriptionLink = LemonDescriptionLink
): JSX.Element {
    const providerDocsUrl = 'https://posthog.com/docs/terraform'
    const exampleRepoUrl =
        'https://github.com/PostHog/posthog/tree/master/terraform/us/project-2/team-analytics-platform'

    if (resource.type === 'access_control') {
        return (
            <>
                Export the access rules of {resource.data.projectName} to a Terraform configuration. It covers default
                project access, role and member project access, and rules for whole resource types. Rules on single
                objects, such as one dashboard, are not included yet. The import blocks let Terraform take over the
                existing rules without recreating them. See the{' '}
                <DescriptionLink to={providerDocsUrl}>PostHog Terraform provider</DescriptionLink> docs for every
                option.
            </>
        )
    }

    const counts = result?.resourceCounts
    const included =
        counts && 'alerts' in counts
            ? [
                  pluralize(counts.insights, 'insight'),
                  pluralize(counts.alerts, 'alert'),
                  pluralize(counts.hogFunctions, 'destination'),
              ].join(', ')
            : ''

    return (
        <>
            <span>{included && `Includes ${included}. `}</span>
            See the <DescriptionLink to={providerDocsUrl}>provider docs</DescriptionLink> or{' '}
            <DescriptionLink to={exampleRepoUrl}>example configuration</DescriptionLink>.
        </>
    )
}

export function TerraformExportModal({
    isOpen,
    onClose,
    resource,
    'data-attr': dataAttr,
}: TerraformExportModalProps): JSX.Element {
    const baseName = getBaseName(resource)
    const state = useTerraformExport(resource, isOpen)
    const handleDownload = useTerraformDownload(state.result, baseName)
    const [tab, setTab] = useState<'prompt' | 'terraform'>('prompt')
    const showPrompt = resource.type !== 'access_control' && tab === 'prompt'

    useEffect(() => {
        if (isOpen) {
            setTab('prompt')
        }
    }, [isOpen])

    const filename = `${baseName}.tf`
    const content = showPrompt ? state.prompt : state.result
    const disabledReason = state.loading ? 'Loading...' : content ? undefined : 'Export failed'

    return (
        <LemonModal
            isOpen={isOpen}
            onClose={onClose}
            title="Manage with Terraform"
            data-attr={dataAttr}
            width={resource.type === 'access_control' ? undefined : 720}
            description={resource.type === 'access_control' ? getDescription(resource, state.result) : undefined}
            footer={
                <div className="flex flex-wrap gap-2 justify-between w-full">
                    <LemonButton type="secondary" onClick={onClose}>
                        Close
                    </LemonButton>
                    {showPrompt ? (
                        <LemonButton
                            type="primary"
                            icon={<IconCopy />}
                            data-attr="terraform-copy-prompt"
                            disabledReason={disabledReason}
                            onClick={async () => {
                                if (state.prompt && (await copyToClipboard(state.prompt, 'prompt'))) {
                                    posthog.capture('terraform prompt copied', { resource_type: resource.type })
                                }
                            }}
                        >
                            Copy prompt
                        </LemonButton>
                    ) : (
                        <LemonButton
                            type="primary"
                            data-attr="terraform-download"
                            icon={<IconDownload />}
                            onClick={handleDownload}
                            disabledReason={disabledReason}
                        >
                            {`Download ${midEllipsis(filename, 34)}`}
                        </LemonButton>
                    )}
                </div>
            }
        >
            <div className="flex flex-col gap-3">
                {resource.type === 'access_control' ? (
                    <TerraformLockToggle
                        organizationId={resource.data.organizationId}
                        projectId={resource.data.projectId}
                    />
                ) : (
                    <LemonTabs
                        barClassName="mb-0"
                        activeKey={tab}
                        onChange={setTab}
                        tabs={[
                            { key: 'prompt', label: 'Agent prompt', 'data-attr': 'terraform-prompt-tab' },
                            { key: 'terraform', label: 'Terraform', 'data-attr': 'terraform-code-tab' },
                        ]}
                    />
                )}
                <TerraformPreview resource={resource} state={state} showPrompt={showPrompt} />
            </div>
        </LemonModal>
    )
}

function TerraformPreview({
    resource,
    state,
    showPrompt,
}: {
    resource: TerraformExportResource
    state: TerraformExportState
    showPrompt: boolean
}): JSX.Element {
    const [warningsDismissed, setWarningsDismissed] = useState(false)
    if (state.loading) {
        return (
            <div className="space-y-2">
                <LemonSkeleton className="h-4 w-1/2" />
                <LemonSkeleton className="h-32" />
            </div>
        )
    }

    if (showPrompt && state.prompt) {
        return (
            <>
                <p className="mb-0">
                    Review the JSON for sensitive data before pasting the prompt into your coding agent.
                </p>
                <pre
                    className="m-0 max-h-96 overflow-auto whitespace-pre-wrap break-words rounded border bg-fill-primary p-3 text-xs ph-no-capture"
                    translate="no"
                    tabIndex={0}
                >
                    {state.prompt}
                </pre>
            </>
        )
    }
    if (!state.result) {
        return <LemonBanner type="error">{state.error}</LemonBanner>
    }

    return (
        <>
            {resource.type !== 'access_control' && <p className="mb-0">{getDescription(resource, state.result)}</p>}
            {state.result.warnings.length > 0 && !warningsDismissed && (
                <LemonBanner type="warning" onClose={() => setWarningsDismissed(true)}>
                    <div>
                        <strong>Warnings:</strong>
                        <ul className="list-disc ml-4 mt-1 mb-0">
                            {state.result.warnings.map((warning, index) => (
                                <li key={index}>{warning}</li>
                            ))}
                        </ul>
                    </div>
                </LemonBanner>
            )}

            <CodeSnippet
                language={Language.HCL}
                wrap
                thing="Terraform configuration"
                maxLinesWithoutExpansion={resource.type === 'access_control' ? undefined : 80}
                onCopy={() => posthog.capture('terraform configuration copied', { resource_type: resource.type })}
            >
                {state.result.hcl}
            </CodeSnippet>
        </>
    )
}
