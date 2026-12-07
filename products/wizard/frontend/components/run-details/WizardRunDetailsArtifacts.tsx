import { IconArrowRight, IconExternal, IconGitBranch, IconGithub, IconNotebook, IconPiggyBank } from '@posthog/icons'
import {
    Button,
    Item,
    ItemActions,
    ItemContent,
    ItemDescription,
    ItemGroup,
    ItemMedia,
    ItemTitle,
    Skeleton,
} from '@posthog/quill-primitives'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { pluralize } from 'lib/utils/strings'
import { urls } from 'scenes/urls'

import type {
    WizardRunApi,
    WizardRunArtifactApi,
    WizardRunGitDiffArtifactApi,
    WizardRunNotebookArtifactApi,
    WizardRunSpendProjectionArtifactApi,
} from '../../generated/api.schemas'
import { formatArtifactSize } from '../../lib/wizardRunDisplay'
import { formatSpendRange } from '../../lib/wizardSpendDisplay'
import { WizardRunDiffStats } from '../run-diff/WizardRunDiffStats'

export function WizardRunDetailsArtifacts({
    run,
    artifacts,
    error,
    loading,
    onOpenDiff,
    onArtifactClick,
    onRetry,
}: {
    run: WizardRunApi
    artifacts: WizardRunArtifactApi[]
    error: string | null
    loading: boolean
    onOpenDiff: (artifact: WizardRunGitDiffArtifactApi) => void
    onArtifactClick: (artifact: WizardRunArtifactApi, source: 'artifacts_section') => void
    onRetry: () => void
}): JSX.Element {
    if (loading) {
        return (
            <div className="flex flex-col gap-2">
                <Skeleton className="h-12 w-full" />
                <Skeleton className="h-12 w-full" />
            </div>
        )
    }

    if (error && artifacts.length === 0) {
        return (
            <Item tone="destructive" variant="outline">
                <ItemContent>
                    <ItemDescription>{error}</ItemDescription>
                    <Button variant="outline" size="sm" onClick={onRetry}>
                        Try again
                    </Button>
                </ItemContent>
            </Item>
        )
    }

    if (artifacts.length === 0) {
        return <p className="m-0 text-sm text-muted">{noArtifactsMessage(run)}</p>
    }

    const pullRequest = artifacts.find((artifact) => artifact.artifact_type === 'pull_request')
    const gitDiff = artifacts.find((artifact) => artifact.artifact_type === 'git_diff')
    const notebook = artifacts.find((artifact) => artifact.artifact_type === 'notebook')
    const projection = artifacts.find((artifact) => artifact.artifact_type === 'spend_projection')

    return (
        <ItemGroup className="gap-2">
            {pullRequest && (
                <Item
                    size="sm"
                    variant="outline"
                    className="hover:bg-fill-hover"
                    render={<LinkPrimitive to={pullRequest.url} target="_blank" />}
                    onClick={() => onArtifactClick(pullRequest, 'artifacts_section')}
                >
                    <ItemMedia>
                        <IconGithub />
                    </ItemMedia>
                    <ItemContent>
                        <ItemTitle className="text-foreground">Pull request #{pullRequest.number}</ItemTitle>
                        <ItemDescription className="flex min-w-0 items-center gap-1">
                            <IconGitBranch className="shrink-0" />
                            <span className="truncate">{pullRequest.base_branch}</span>
                            <IconArrowRight className="shrink-0" />
                            <span className="truncate">{pullRequest.head_branch}</span>
                        </ItemDescription>
                    </ItemContent>
                    <ItemActions>
                        <IconExternal className="size-4 shrink-0 text-muted" />
                    </ItemActions>
                </Item>
            )}
            {gitDiff && (
                <Item
                    size="sm"
                    variant="outline"
                    className="hover:bg-fill-hover"
                    render={
                        <button
                            type="button"
                            onClick={() => onOpenDiff(gitDiff)}
                            data-attr="wizard-run-open-git-diff"
                        />
                    }
                >
                    <ItemMedia>
                        <IconGitBranch />
                    </ItemMedia>
                    <ItemContent>
                        <ItemTitle className="text-foreground">Git diff</ItemTitle>
                        <ItemDescription>{formatArtifactSize(gitDiff.size_bytes)}</ItemDescription>
                    </ItemContent>
                    <ItemActions>
                        <WizardRunDiffStats additions={gitDiff.additions} removals={gitDiff.removals} />
                        <IconArrowRight className="size-4 shrink-0 text-muted" />
                    </ItemActions>
                </Item>
            )}
            {notebook && (
                <NotebookItem notebook={notebook} onClick={() => onArtifactClick(notebook, 'artifacts_section')} />
            )}
            {projection && <SpendProjectionItem projection={projection} />}
        </ItemGroup>
    )
}

function noArtifactsMessage(run: WizardRunApi): string {
    return run.status === 'created' || run.status === 'running'
        ? 'Artifacts will appear here when the Wizard produces them.'
        : 'This run did not produce any artifacts.'
}

function NotebookItem({
    notebook,
    onClick,
}: {
    notebook: WizardRunNotebookArtifactApi
    onClick: () => void
}): JSX.Element {
    const created = [
        notebook.dashboard_ids.length > 0 && pluralize(notebook.dashboard_ids.length, 'dashboard'),
        notebook.insight_ids.length > 0 && pluralize(notebook.insight_ids.length, 'insight'),
    ].filter(Boolean)

    return (
        <Item
            size="sm"
            variant="outline"
            className="hover:bg-fill-hover"
            render={<LinkPrimitive to={urls.notebook(notebook.short_id)} />}
            onClick={onClick}
            data-attr="wizard-run-open-notebook"
        >
            <ItemMedia>
                <IconNotebook />
            </ItemMedia>
            <ItemContent>
                <ItemTitle className="text-foreground">Notebook</ItemTitle>
                <ItemDescription>{created.length > 0 ? created.join(' and ') : 'Settings to change'}</ItemDescription>
            </ItemContent>
            <ItemActions>
                <IconArrowRight className="size-4 shrink-0 text-muted" />
            </ItemActions>
        </Item>
    )
}

function SpendProjectionItem({ projection }: { projection: WizardRunSpendProjectionArtifactApi }): JSX.Element {
    const { low, high } = projection.saving_monthly

    return (
        <Item size="sm" variant="outline" data-attr="wizard-run-spend-projection">
            <ItemMedia>
                <IconPiggyBank />
            </ItemMedia>
            <ItemContent>
                <ItemTitle className="text-foreground">Spend projection</ItemTitle>
                <ItemDescription>
                    {high > 0 ? `Save about ${formatSpendRange(low, high)} a month` : 'No savings found'}
                </ItemDescription>
            </ItemContent>
        </Item>
    )
}
