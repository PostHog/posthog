import { LemonDialog, LemonInput, LemonTextArea } from '@posthog/lemon-ui'

import { GitHubRepositorySelectField } from 'lib/integrations/GitHubIntegrationHelpers'
import { JiraProjectSelectField } from 'lib/integrations/JiraIntegrationHelpers'
import { LinearTeamSelectField } from 'lib/integrations/LinearIntegrationHelpers'
import { LemonField } from 'lib/lemon-ui/LemonField'

import type { ExternalIssueCreateConfigApi } from '../../generated/api.schemas'
import { ISSUE_TRACKER_LABELS, type IssueTrackerIntegration } from './issueTrackers'
import { singleFlight } from './singleFlight'

interface CreateIssueFormValues {
    title: string
    text: string
    repositories: string[]
    teamIds: string[]
    projectKeys: string[]
}

function issueLocationField(integration: IssueTrackerIntegration): JSX.Element | null {
    switch (integration.kind) {
        case 'github':
            return <GitHubRepositorySelectField integrationId={integration.id} />
        case 'linear':
            return <LinearTeamSelectField integrationId={integration.id} />
        case 'jira':
            return <JiraProjectSelectField integrationId={integration.id} />
        case 'gitlab':
            return null
    }
}

function createConfig(
    integration: IssueTrackerIntegration,
    values: CreateIssueFormValues
): ExternalIssueCreateConfigApi {
    const textField = integration.kind === 'github' || integration.kind === 'gitlab' ? 'body' : 'description'
    return {
        title: values.title,
        [textField]: values.text,
        ...(integration.kind === 'github' ? { repository: values.repositories[0] } : {}),
        ...(integration.kind === 'linear' ? { team_id: values.teamIds[0] } : {}),
        ...(integration.kind === 'jira' ? { project_key: values.projectKeys[0] } : {}),
    }
}

/** Opens a form to create an issue in the tracker. The dialog stays open when onSubmit throws. */
export function openCreateIssueDialog({
    integration,
    onSubmit,
}: {
    integration: IssueTrackerIntegration
    onSubmit: (create: ExternalIssueCreateConfigApi) => Promise<void>
}): void {
    const isJira = integration.kind === 'jira'
    const initialValues: CreateIssueFormValues = {
        title: '',
        text: '',
        repositories: [],
        teamIds: [],
        projectKeys: [],
    }
    LemonDialog.openForm({
        title: `Create ${ISSUE_TRACKER_LABELS[integration.kind]} issue`,
        width: '36rem',
        shouldAwaitSubmit: true,
        primaryButtonProps: { children: 'Create issue' },
        initialValues,
        content: (
            <div className="flex flex-col gap-y-2">
                {issueLocationField(integration)}
                <LemonField name="title" label={isJira ? 'Summary' : 'Title'}>
                    <LemonInput data-attr="ticket-create-issue-title" placeholder="What needs fixing" size="small" />
                </LemonField>
                <LemonField
                    name="text"
                    label={isJira || integration.kind === 'linear' ? 'Description' : 'Body'}
                    help="The issue gets a link to this ticket. Customer messages are not copied into it."
                >
                    <LemonTextArea data-attr="ticket-create-issue-text" placeholder="Optional" maxRows={12} />
                </LemonField>
            </div>
        ),
        errors: {
            title: (title) => (!title?.trim() ? `Enter a ${isJira ? 'summary' : 'title'}` : undefined),
            repositories: (repositories) =>
                integration.kind === 'github' && !repositories?.length ? 'Choose a repository' : undefined,
            teamIds: (teamIds) => (integration.kind === 'linear' && !teamIds?.length ? 'Choose a team' : undefined),
            projectKeys: (projectKeys) =>
                integration.kind === 'jira' && !projectKeys?.length ? 'Choose a project' : undefined,
        },
        onSubmit: singleFlight(async (values) => {
            await onSubmit(createConfig(integration, values as CreateIssueFormValues))
        }),
    })
}
