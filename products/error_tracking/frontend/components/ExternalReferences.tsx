import { BuiltLogic, useActions, useMountedLogic, useValues } from 'kea'
import posthog from 'posthog-js'

import { IconPlus } from '@posthog/icons'
import { LemonDialog, LemonInput, LemonInputSelect, LemonTextArea, Link } from '@posthog/lemon-ui'

import { stackFrameLogic } from 'lib/components/Errors/Frame/stackFrameLogic'
import { ErrorTrackingFingerprint } from 'lib/components/Errors/types'
import { GitHubRepositoryPicker, GitHubRepositorySelectField } from 'lib/integrations/GitHubIntegrationHelpers'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { JiraProjectSelectField } from 'lib/integrations/JiraIntegrationHelpers'
import { LinearTeamSelectField } from 'lib/integrations/LinearIntegrationHelpers'
import { ICONS } from 'lib/integrations/utils'
import { IconLink } from 'lib/lemon-ui/icons'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { ButtonPrimitive } from 'lib/ui/Button/ButtonPrimitives'
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuTrigger,
} from 'lib/ui/DropdownMenu/DropdownMenu'
import { WrappingLoadingSkeleton } from 'lib/ui/WrappingLoadingSkeleton/WrappingLoadingSkeleton'
import { addProjectIdIfMissing } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'

import { ErrorTrackingExternalReference, ErrorTrackingRelationalIssue } from '~/queries/schema/schema-general'
import { IntegrationKind, IntegrationType } from '~/types'

import {
    ErrorTrackingExternalIssueResultApi,
    ErrorTrackingExternalIssueResultApiExternalContext,
} from '../generated/api.schemas'
import {
    errorTrackingIssueSceneLogic,
    errorTrackingIssueSceneLogicType,
} from '../scenes/ErrorTrackingIssueScene/errorTrackingIssueSceneLogic'
import { ExternalIssueAssigneeField } from './ExternalIssueAssigneeField'
import { appendStacktrace, getStacktrace } from './externalIssueBody'
import { externalIssueSearchLogic } from './externalIssueSearchLogic'
import { IncludeStacktraceField } from './IncludeStacktraceField'

const ERROR_TRACKING_INTEGRATIONS = ['linear', 'github', 'gitlab', 'jira'] as const satisfies readonly IntegrationKind[]

type onSubmitFormType = (integrationId: number, config: Record<string, string>, includeStacktrace: boolean) => void
type onSubmitLinkType = (
    integrationId: number,
    externalContext: ErrorTrackingExternalIssueResultApiExternalContext
) => void
type ErrorTrackingIntegrationKind = (typeof ERROR_TRACKING_INTEGRATIONS)[number]
type ErrorTrackingIntegration = IntegrationType & { kind: ErrorTrackingIntegrationKind }
type ErrorTrackingIssueSceneBuiltLogic = BuiltLogic<errorTrackingIssueSceneLogicType>

// The dialog otherwise sizes to its widest line, so it would resize when the stack trace preview is shown or hidden.
const CREATE_ISSUE_DIALOG_WIDTH = '40rem'

const PROVIDER_LABELS: Record<ErrorTrackingIntegrationKind, string> = {
    github: 'GitHub',
    gitlab: 'GitLab',
    linear: 'Linear',
    jira: 'Jira',
}

const EXTERNAL_REFERENCE_FORM_BUILDERS: Record<
    ErrorTrackingIntegrationKind,
    (
        issue: ErrorTrackingRelationalIssue,
        issueUrl: string,
        sceneLogic: ErrorTrackingIssueSceneBuiltLogic,
        integration: ErrorTrackingIntegration,
        onSubmit: onSubmitFormType
    ) => void
> = {
    github: createGitHubIssueForm,
    gitlab: createGitLabIssueForm,
    linear: createLinearIssueForm,
    jira: createJiraIssueForm,
}

export interface ExternalReferenceActions {
    loading: boolean
    busy: boolean
    references: ErrorTrackingExternalReference[]
    integrations: IntegrationType[]
    labelFor: (reference: ErrorTrackingExternalReference) => string
    providerFor: (reference: ErrorTrackingExternalReference) => string
    trackClick: (reference: ErrorTrackingExternalReference) => void
    createIssue: (integration: IntegrationType) => void
    linkIssue: (integration: IntegrationType) => void
}

/** The issue's linked external issues and the create and link flows, shared by the side panel and the Metadata menu. */
export function useExternalReferenceActions(): ExternalReferenceActions {
    const sceneLogic = useMountedLogic(errorTrackingIssueSceneLogic)
    const { issue, issueLoading, issueFingerprints } = useValues(sceneLogic)
    const { createExternalReference, linkExternalReference } = useActions(sceneLogic)
    const { getIntegrationsByKind, integrationsLoading } = useValues(integrationsLogic)
    const providerFor = (reference: ErrorTrackingExternalReference): string =>
        PROVIDER_LABELS[reference.integration.kind as ErrorTrackingIntegrationKind]

    return {
        loading: !issue || integrationsLoading,
        busy: !!issue && issueLoading,
        references: issue?.external_issues ?? [],
        integrations: getIntegrationsByKind([...ERROR_TRACKING_INTEGRATIONS]),
        labelFor: (reference) => reference.title || providerFor(reference),
        providerFor,
        trackClick: (reference) => {
            posthog.capture('error_tracking_external_issue_clicked', {
                issue_id: issue?.id,
                integration_kind: reference.integration.kind,
            })
        },
        createIssue: (integration) => {
            const buildForm = EXTERNAL_REFERENCE_FORM_BUILDERS[integration.kind as ErrorTrackingIntegrationKind]
            if (issue && buildForm) {
                buildForm(
                    issue,
                    getIssueUrl(issueFingerprints),
                    sceneLogic,
                    integration as ErrorTrackingIntegration,
                    createExternalReference
                )
            }
        },
        linkIssue: (integration) => {
            linkExistingIssueForm(integration as ErrorTrackingIntegration, linkExternalReference)
        },
    }
}

export const ExternalReferences = (): JSX.Element | null => {
    const { loading, busy, references, integrations, labelFor, trackClick, createIssue, linkIssue } =
        useExternalReferenceActions()

    if (loading) {
        return (
            <WrappingLoadingSkeleton fullWidth>
                <ButtonPrimitive menuItem aria-hidden>
                    Loading
                </ButtonPrimitive>
            </WrappingLoadingSkeleton>
        )
    }

    return (
        <div className="flex flex-col gap-y-1">
            {references.map((reference: ErrorTrackingExternalReference) => (
                <Link
                    key={reference.id}
                    to={reference.external_url}
                    target="_blank"
                    onClick={() => trackClick(reference)}
                >
                    <ButtonPrimitive fullWidth disabled={busy}>
                        <div className="flex items-center gap-2 min-w-0 w-full">
                            <IntegrationIcon kind={reference.integration.kind} />
                            <span className="truncate min-w-0 flex-1 text-left">{labelFor(reference)}</span>
                            {reference.external_id && (
                                <span className="text-sm text-muted flex-shrink-0 ml-auto">
                                    {reference.external_id}
                                </span>
                            )}
                        </div>
                    </ButtonPrimitive>
                </Link>
            ))}
            {integrations.length === 0 ? (
                <SetupIntegrationsButton />
            ) : (
                <>
                    <IntegrationActionButton
                        integrations={integrations}
                        icon={<IconPlus />}
                        label="Create issue"
                        busyLabel="Creating issue..."
                        busy={busy}
                        onSelect={createIssue}
                    />
                    <IntegrationActionButton
                        integrations={integrations}
                        icon={<IconLink />}
                        label="Link existing issue"
                        busyLabel="Linking issue..."
                        busy={busy}
                        onSelect={linkIssue}
                    />
                </>
            )}
        </div>
    )
}

// Renders one action (create / link) as a single button for one integration, or a dropdown to pick
// the integration when several are connected.
function IntegrationActionButton({
    integrations,
    icon,
    label,
    busyLabel,
    busy,
    onSelect,
}: {
    integrations: IntegrationType[]
    icon: JSX.Element
    label: string
    busyLabel: string
    busy: boolean
    onSelect: (integration: IntegrationType) => void
}): JSX.Element {
    if (integrations.length === 1) {
        return (
            <ButtonPrimitive fullWidth onClick={() => onSelect(integrations[0])} disabled={busy}>
                {icon}
                {busy ? busyLabel : label}
            </ButtonPrimitive>
        )
    }

    return (
        <DropdownMenu>
            <DropdownMenuTrigger asChild>
                <ButtonPrimitive fullWidth disabled={busy}>
                    {icon}
                    {busy ? busyLabel : label}
                </ButtonPrimitive>
            </DropdownMenuTrigger>

            <DropdownMenuContent loop matchTriggerWidth>
                <DropdownMenuGroup>
                    {integrations.map((integration: IntegrationType) => (
                        <DropdownMenuItem key={integration.id} asChild>
                            <ButtonPrimitive menuItem onClick={() => onSelect(integration)}>
                                <IntegrationIcon kind={integration.kind} />
                                {integration.display_name}
                            </ButtonPrimitive>
                        </DropdownMenuItem>
                    ))}
                </DropdownMenuGroup>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}

function SetupIntegrationsButton(): JSX.Element {
    return (
        <Link
            to={urls.settings('environment-error-tracking', 'error-tracking-integrations')}
            buttonProps={{ variant: 'panel', fullWidth: true, menuItem: true }}
            tooltip="Go to integrations configuration"
            target="_blank"
        >
            Set up integrations
        </Link>
    )
}

// Link through the fingerprint redirect page when possible — it resolves to whatever issue the
// fingerprint belongs to at click time, so external issue links survive merges. Fingerprints are
// listed oldest-first; the oldest one is the stable, canonical one for an issue.
function getIssueUrl(fingerprints: ErrorTrackingFingerprint[]): string {
    const canonicalFingerprint = fingerprints[0]?.fingerprint
    if (canonicalFingerprint) {
        return `${window.location.origin}${addProjectIdIfMissing(urls.errorTrackingFingerprint(canonicalFingerprint))}`
    }
    return `${window.location.origin}${window.location.pathname}`
}

// The event and its frame records can finish loading after the dialog opens, so the trace is built at submit time.
function getSubmittedBody(
    sceneLogic: ErrorTrackingIssueSceneBuiltLogic,
    text: string,
    includeStacktrace: boolean
): string {
    if (!includeStacktrace) {
        return text
    }
    const { selectedEvent, initialEvent } = sceneLogic.values
    return appendStacktrace(
        text,
        getStacktrace(selectedEvent ?? initialEvent, stackFrameLogic.values.stackFrameRecords)
    )
}

function withAssignee(config: Record<string, string>, assignees: string[] | undefined): Record<string, string> {
    const assignee = assignees?.[0]
    return assignee ? { ...config, assignee } : config
}

function createGitHubIssueForm(
    issue: ErrorTrackingRelationalIssue,
    issueUrl: string,
    sceneLogic: ErrorTrackingIssueSceneBuiltLogic,
    integration: ErrorTrackingIntegration,
    onSubmit: onSubmitFormType
): void {
    LemonDialog.openForm({
        title: 'Create GitHub issue',
        width: CREATE_ISSUE_DIALOG_WIDTH,
        shouldAwaitSubmit: true,
        initialValues: {
            title: issue.name,
            body: `**PostHog issue:** ${issueUrl}`,
            includeStacktrace: true,
            integrationId: integration.id,
            repositories: [],
            assignees: [],
        },
        content: (
            <div className="flex flex-col gap-y-2">
                <GitHubRepositorySelectField integrationId={integration.id} />
                <ExternalIssueAssigneeField integrationId={integration.id} kind="github" />
                <LemonField name="title" label="Title">
                    <LemonInput data-attr="issue-title" placeholder="Issue title" size="small" />
                </LemonField>
                <LemonField name="body" label="Body">
                    <LemonTextArea data-attr="issue-body" placeholder="Start typing..." maxRows={12} />
                </LemonField>
                <IncludeStacktraceField sceneLogic={sceneLogic} bodyField="body" />
            </div>
        ),
        errors: {
            title: (title) => (!title ? 'You must enter a title' : undefined),
            repositories: (repositories) =>
                repositories && repositories.length === 0 ? 'You must choose a repository' : undefined,
        },
        onSubmit: ({ title, body, includeStacktrace, repositories, assignees }) => {
            const submittedBody = getSubmittedBody(sceneLogic, body, includeStacktrace)
            onSubmit(
                integration.id,
                withAssignee({ repository: repositories[0], title, body: submittedBody }, assignees),
                submittedBody !== body
            )
        },
    })
}

function createGitLabIssueForm(
    issue: ErrorTrackingRelationalIssue,
    issueUrl: string,
    sceneLogic: ErrorTrackingIssueSceneBuiltLogic,
    integration: ErrorTrackingIntegration,
    onSubmit: onSubmitFormType
): void {
    LemonDialog.openForm({
        title: 'Create GitLab issue',
        width: CREATE_ISSUE_DIALOG_WIDTH,
        shouldAwaitSubmit: true,
        initialValues: {
            title: issue.name,
            body: `**PostHog issue:** ${issueUrl}`,
            includeStacktrace: true,
            integrationId: integration.id,
            assignees: [],
        },
        content: (
            <div className="flex flex-col gap-y-2">
                <ExternalIssueAssigneeField integrationId={integration.id} kind="gitlab" />
                <LemonField name="title" label="Title">
                    <LemonInput data-attr="issue-title" placeholder="Issue title" size="small" />
                </LemonField>
                <LemonField name="body" label="Body">
                    <LemonTextArea data-attr="issue-body" placeholder="Start typing..." maxRows={12} />
                </LemonField>
                <IncludeStacktraceField sceneLogic={sceneLogic} bodyField="body" />
            </div>
        ),
        errors: {
            title: (title) => (!title ? 'You must enter a title' : undefined),
        },
        onSubmit: ({ title, body, includeStacktrace, assignees }) => {
            const submittedBody = getSubmittedBody(sceneLogic, body, includeStacktrace)
            onSubmit(integration.id, withAssignee({ title, body: submittedBody }, assignees), submittedBody !== body)
        },
    })
}

function createLinearIssueForm(
    issue: ErrorTrackingRelationalIssue,
    _issueUrl: string,
    sceneLogic: ErrorTrackingIssueSceneBuiltLogic,
    integration: ErrorTrackingIntegration,
    onSubmit: onSubmitFormType
): void {
    LemonDialog.openForm({
        title: 'Create Linear issue',
        width: CREATE_ISSUE_DIALOG_WIDTH,
        shouldAwaitSubmit: true,
        initialValues: {
            title: issue.name,
            description: '',
            includeStacktrace: true,
            integrationId: integration.id,
            teamIds: [],
            assignees: [],
        },
        content: (
            <div className="flex flex-col gap-y-2">
                <LinearTeamSelectField integrationId={integration.id} />
                <ExternalIssueAssigneeField integrationId={integration.id} kind="linear" />
                <LemonField name="title" label="Title">
                    <LemonInput data-attr="issue-title" placeholder="Issue title" size="small" />
                </LemonField>
                <LemonField name="description" label="Description">
                    <LemonTextArea data-attr="issue-description" placeholder="Start typing..." maxRows={12} />
                </LemonField>
                <IncludeStacktraceField sceneLogic={sceneLogic} bodyField="description" />
            </div>
        ),
        errors: {
            title: (title) => (!title ? 'You must enter a title' : undefined),
            teamIds: (teamIds) => (teamIds && teamIds.length === 0 ? 'You must choose a team' : undefined),
        },
        onSubmit: ({ title, description, includeStacktrace, teamIds, assignees }) => {
            const submittedDescription = getSubmittedBody(sceneLogic, description, includeStacktrace)
            onSubmit(
                integration.id,
                withAssignee({ team_id: teamIds[0], title, description: submittedDescription }, assignees),
                submittedDescription !== description
            )
        },
    })
}

function createJiraIssueForm(
    issue: ErrorTrackingRelationalIssue,
    issueUrl: string,
    sceneLogic: ErrorTrackingIssueSceneBuiltLogic,
    integration: ErrorTrackingIntegration,
    onSubmit: onSubmitFormType
): void {
    LemonDialog.openForm({
        title: 'Create Jira issue',
        width: CREATE_ISSUE_DIALOG_WIDTH,
        shouldAwaitSubmit: true,
        initialValues: {
            title: issue.name,
            description: `PostHog issue: ${issueUrl}`,
            includeStacktrace: true,
            integrationId: integration.id,
            projectKeys: [],
            assignees: [],
        },
        content: (
            <div className="flex flex-col gap-y-2">
                <JiraProjectSelectField integrationId={integration.id} />
                <ExternalIssueAssigneeField integrationId={integration.id} kind="jira" />
                <LemonField name="title" label="Summary">
                    <LemonInput data-attr="jira-issue-title" placeholder="Issue summary" size="small" />
                </LemonField>
                <LemonField name="description" label="Description">
                    <LemonTextArea data-attr="jira-issue-description" placeholder="Start typing..." maxRows={12} />
                </LemonField>
                <IncludeStacktraceField sceneLogic={sceneLogic} bodyField="description" />
            </div>
        ),
        errors: {
            title: (title) => (!title ? 'You must enter a summary' : undefined),
            projectKeys: (projectKeys) =>
                projectKeys && projectKeys.length === 0 ? 'You must choose a project' : undefined,
        },
        onSubmit: ({ title, description, includeStacktrace, projectKeys, assignees }) => {
            const submittedDescription = getSubmittedBody(sceneLogic, description, includeStacktrace)
            onSubmit(
                integration.id,
                withAssignee({ project_key: projectKeys[0], title, description: submittedDescription }, assignees),
                submittedDescription !== description
            )
        },
    })
}

function linkExistingIssueForm(integration: ErrorTrackingIntegration, onSubmit: onSubmitLinkType): void {
    const label = PROVIDER_LABELS[integration.kind]
    LemonDialog.openForm({
        title: `Link existing ${label} issue`,
        shouldAwaitSubmit: true,
        initialValues: { externalIssue: null as ErrorTrackingExternalIssueResultApi | null },
        content: (
            <LemonField name="externalIssue" label="Issue">
                <ExistingIssueSelect integrationId={integration.id} kind={integration.kind} />
            </LemonField>
        ),
        errors: {
            externalIssue: (externalIssue) => (!externalIssue ? 'You must select an issue' : undefined),
        },
        onSubmit: ({ externalIssue }) => {
            if (externalIssue) {
                onSubmit(integration.id, { ...externalIssue.external_context, title: externalIssue.title })
            }
        },
    })
}

// Searchable picker of existing provider issues. Search state lives in externalIssueSearchLogic;
// this component only bridges the LemonField value/onChange to the selected issue.
function ExistingIssueSelect({
    integrationId,
    kind,
    value,
    onChange,
}: {
    integrationId: number
    kind: ErrorTrackingIntegrationKind
    value?: ErrorTrackingExternalIssueResultApi | null
    onChange?: (value: ErrorTrackingExternalIssueResultApi | null) => void
}): JSX.Element {
    const requiresRepository = kind === 'github'
    const logic = externalIssueSearchLogic({ integrationId, requiresRepository })
    const { repository, results, resultsLoading } = useValues(logic)
    const { setRepository, inputChanged, issueSelected } = useActions(logic)

    const optionKey = (result: ErrorTrackingExternalIssueResultApi): string => result.url || `${result.id}`
    const selectedKey = value ? optionKey(value) : null
    const options = results.map((result) => ({
        key: optionKey(result),
        label: `${result.title} ${formatExternalIssueId(result.id, kind)}`,
        labelComponent: externalIssueOptionLabel(result, kind),
    }))
    // A results refresh must not visually drop a valid selection, so the selected
    // issue stays in the options even when the fresh results no longer include it.
    if (value && selectedKey && !options.some((option) => option.key === selectedKey)) {
        options.push({
            key: selectedKey,
            label: `${value.title} ${formatExternalIssueId(value.id, kind)}`,
            labelComponent: externalIssueOptionLabel(value, kind),
        })
    }

    return (
        <div className="flex flex-col gap-y-2">
            {requiresRepository && (
                <GitHubRepositoryPicker
                    integrationId={integrationId}
                    value={repository}
                    onChange={(newRepository) => {
                        setRepository(newRepository ?? '')
                        onChange?.(null)
                    }}
                />
            )}
            <LemonInputSelect
                mode="single"
                data-attr="select-existing-issue"
                popoverClassName="[&_.LemonButton__content>span]:grow [&_.LemonButton__content>span]:min-w-0"
                placeholder={
                    requiresRepository && !repository ? 'Select a repository first...' : 'Search for an issue...'
                }
                disabled={requiresRepository && !repository}
                loading={resultsLoading}
                // Results are already filtered by the provider; the client-side fuzzy filter
                // would hide valid matches whose titles don't contain the raw query text.
                disableFiltering
                options={options}
                value={selectedKey ? [selectedKey] : []}
                onInputChange={(query) => {
                    inputChanged(query)
                    // Typing a new query invalidates the current pick - submitting while results
                    // refresh must not link the previously selected issue.
                    if (query.trim() && value) {
                        onChange?.(null)
                    }
                }}
                onChange={(selection) => {
                    const key = selection[0] ?? null
                    const selected =
                        results.find((result) => optionKey(result) === key) ??
                        (key !== null && key === selectedKey ? value : null)
                    if (selected) {
                        issueSelected()
                    }
                    onChange?.(selected ?? null)
                }}
            />
        </div>
    )
}

function externalIssueOptionLabel(
    issue: ErrorTrackingExternalIssueResultApi,
    kind: ErrorTrackingIntegrationKind
): JSX.Element {
    return (
        <span className="flex items-center justify-between gap-2 min-w-0 w-full">
            <span className="truncate">{issue.title}</span>
            <span className="text-muted flex-shrink-0">{formatExternalIssueId(issue.id, kind)}</span>
        </span>
    )
}

function formatExternalIssueId(id: string, kind: ErrorTrackingIntegrationKind): string {
    return (kind === 'github' || kind === 'gitlab') && !id.startsWith('#') ? `#${id}` : id
}

const IntegrationIcon = ({ kind }: { kind: IntegrationKind }): JSX.Element => {
    return <img src={ICONS[kind]} className="w-5 h-5 rounded-sm" />
}
