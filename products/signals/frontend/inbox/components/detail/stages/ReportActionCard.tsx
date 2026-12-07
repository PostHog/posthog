import { ReactNode, useState } from 'react'

import { IconChevronDown, IconExternal, IconPullRequest } from '@posthog/icons'
import {
    Badge,
    Button,
    Item,
    ItemActions,
    ItemContent,
    ItemFooter,
    ItemMedia,
    ItemTitle,
    Text,
    cn,
} from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive, LinkPrimitiveProps } from 'lib/lemon-ui/Link'

import { captureInboxReportAction } from '../../../inboxAnalytics'
import { SignalReport, SignalReportArtefact } from '../../../types'
import { displayConventionalCommitTitle, ParsedPrUrlParts, parsePrUrlParts } from '../../../utils/reportPresentation'
import { ReportPullRequest, reportPullRequests } from '../../../utils/reportPullRequests'
import { parseReportSummary } from '../../../utils/reportSummary'
import { CommitContent } from '../artefactTypes'
import { ReportStageProse } from './ReportStageProse'

type BadgeVariant = 'default' | 'info' | 'success' | 'completed' | 'destructive'

function parseCardPullRequestUrl(url: string): ParsedPrUrlParts | null {
    const storedUrl = url.replace(/[\t\r\n]/g, '').trim()
    const match = /^https?:\/\/(?:www\.)?github\.com(\/[\w-]+\/[\w.-]+\/pull\/\d+)(?:[/?#]|$)/i.exec(storedUrl)
    // The attachment's status describes the stored PR, so only link when the browser resolves to the same PR.
    const parts = match ? parsePrUrlParts(`https://github.com${new URL(storedUrl).pathname}`) : null
    return parts && match?.[1] === `/${parts.repoSlug}/pull/${parts.number}` ? parts : null
}

function workState(
    report: SignalReport,
    pullRequest: ReportPullRequest | null
): { label: string; variant: BadgeVariant } {
    if (!pullRequest) {
        return report.implementation_in_flight || report.assignee
            ? { label: 'In progress', variant: 'info' }
            : { label: 'Ready to start', variant: 'default' }
    }
    if (pullRequest.state === 'merged') {
        return { label: 'Merged', variant: 'completed' }
    }
    if (pullRequest.state === 'closed') {
        return { label: 'Closed', variant: 'destructive' }
    }
    if (pullRequest.state === 'draft') {
        return { label: 'Draft', variant: 'default' }
    }
    return pullRequest.review_decision === 'approved'
        ? { label: 'Approved', variant: 'success' }
        : { label: 'In review', variant: 'info' }
}

/**
 * The commits of the selected pull request, oldest first, with the attribution checks the diff uses: the
 * task that attached the PR pushed them to its repository, and that task attached no other PR there.
 * Null when the commits can't be tied to the PR.
 */
function pullRequestCommits(
    report: SignalReport,
    artefacts: SignalReportArtefact[],
    pullRequest: ReportPullRequest | null
): SignalReportArtefact[] | null {
    const commits = artefacts
        .filter((artefact) => artefact.type === 'commit')
        .sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at))
    const linked = pullRequest ? report.pull_requests?.find((pr) => pr.url === pullRequest.url) : undefined
    if (!pullRequest || !linked) {
        return commits
    }
    const taskId = linked.attached_by?.task_id
    const repository = parseCardPullRequestUrl(pullRequest.url)?.repoSlug.toLowerCase()
    // An unrecognized sibling URL may point to the same repository, making commit attribution ambiguous.
    const sameTaskAndRepository = report.pull_requests?.filter(
        (pr) =>
            pr.attached_by?.task_id === taskId &&
            (parseCardPullRequestUrl(pr.url)?.repoSlug.toLowerCase() ?? repository) === repository
    )
    if (taskId == null || !repository || sameTaskAndRepository?.length !== 1) {
        return null
    }
    return commits.filter(
        (artefact) =>
            artefact.task_id === taskId && (artefact.content as CommitContent).repository?.toLowerCase() === repository
    )
}

/**
 * The one piece of work a report proposes: what to change, where, and how far it has come. It links the
 * pull request once there is one.
 */
export function ReportActionCard({
    report,
    artefacts,
    selectedPullRequest,
    children,
}: {
    report: SignalReport
    artefacts: SignalReportArtefact[]
    /** The pull request picked in the details, which falls back to the primary one. */
    selectedPullRequest: ReportPullRequest
    /** Shown under the proposed change, such as a tracker issue note. */
    children?: ReactNode
}): JSX.Element {
    const [detailsOpen, setDetailsOpen] = useState(false)
    const pullRequest = reportPullRequests(report).length > 0 ? selectedPullRequest : null
    const pullRequestParts = parseCardPullRequestUrl(pullRequest?.url ?? '')
    const pullRequestUrl =
        pullRequestParts && `https://github.com/${pullRequestParts.repoSlug}/pull/${pullRequestParts.number}`
    const commits = pullRequestCommits(report, artefacts, pullRequest) ?? []
    const firstCommit = commits.length > 0 ? (commits[0].content as CommitContent) : null
    const solution =
        parseReportSummary(report.summary).sections.find((section) => section.kind === 'solution')?.body ?? null
    const state = workState(report, pullRequest)
    const repository = pullRequestParts?.repoSlug.toLowerCase() ?? report.repo_slug
    // A commit subject starts in lower case by convention, and this line is a heading.
    const title = displayConventionalCommitTitle(firstCommit?.message ?? report.title, 'Untitled report')
    const titleText = title.charAt(0).toUpperCase() + title.slice(1)
    const aboveLink = cn({ 'relative z-10': pullRequestUrl })

    function pullRequestLinkProps(trigger: 'card' | 'button'): LinkPrimitiveProps {
        const trackOpenPullRequest = (): void =>
            captureInboxReportAction({ report, actionType: 'open_pr', surface: 'detail_pane', extra: { trigger } })

        return {
            to: pullRequestUrl ?? undefined,
            target: '_blank',
            onClickCapture: trackOpenPullRequest,
            onAuxClick: (event) => (event.button === 1 ? trackOpenPullRequest() : undefined),
        }
    }

    return (
        <Item
            variant="outline"
            className={cn('items-start', { 'relative isolate hover:bg-fill-hover': pullRequestUrl })}
            data-attr="inbox-report-action-card"
        >
            <ItemMedia variant="icon">
                <IconPullRequest />
            </ItemMedia>
            <ItemContent className="min-w-0 gap-1.5">
                <Text size="xs" variant="muted" render={<div />} className="flex flex-wrap items-center gap-2">
                    <span className="font-medium">Coding agent</span>
                    <Badge variant={state.variant} className={aboveLink}>
                        {state.label}
                    </Badge>
                </Text>
                <ItemTitle
                    className="text-sm"
                    onDragStartCapture={
                        pullRequestUrl
                            ? (event) => {
                                  event.preventDefault()
                                  event.stopPropagation()
                              }
                            : undefined
                    }
                >
                    {pullRequestUrl ? (
                        <LinkPrimitive
                            {...pullRequestLinkProps('card')}
                            className="ph-no-capture text-inherit after:absolute after:inset-0 after:rounded-sm after:content-[''] focus-visible:outline-none focus-visible:after:ring-2 focus-visible:after:ring-ring"
                            data-attr="inbox-report-action-card-open-pr"
                        >
                            {titleText}
                        </LinkPrimitive>
                    ) : (
                        titleText
                    )}
                </ItemTitle>
                {solution && (
                    <div className={cn({ '[&_:is(a,button)]:relative [&_:is(a,button)]:z-10': pullRequestUrl })}>
                        <ReportStageProse markdown={solution} tone="muted" size="xs" />
                    </div>
                )}
                <div className="flex flex-wrap items-center gap-1.5 pt-1">
                    {repository && (
                        <Badge variant="default" className={cn('font-mono', aboveLink)}>
                            {repository}
                        </Badge>
                    )}
                    {pullRequestParts && (
                        <Badge variant="default" className={cn('font-mono', aboveLink)}>
                            {`#${pullRequestParts.number}`}
                        </Badge>
                    )}
                    {firstCommit?.branch && (
                        <Badge variant="default" className={cn('max-w-full truncate font-mono', aboveLink)}>
                            {firstCommit.branch}
                        </Badge>
                    )}
                </div>
                {children && <div className={cn({ 'relative z-10 self-start': pullRequestUrl })}>{children}</div>}
            </ItemContent>
            {pullRequestUrl && (
                <ItemActions className="relative z-10 self-start">
                    <Button
                        variant="outline"
                        render={<LinkPrimitive {...pullRequestLinkProps('button')} className="ph-no-capture" />}
                        data-attr="inbox-report-action-open-pr"
                    >
                        Open pull request
                        <IconExternal />
                    </Button>
                </ItemActions>
            )}
            {commits.length > 0 && (
                <ItemFooter className="justify-end border-t border-border pt-2">
                    <Button
                        variant="link-muted"
                        size="sm"
                        aria-expanded={detailsOpen}
                        className={aboveLink}
                        onClick={() => setDetailsOpen(!detailsOpen)}
                        data-attr="inbox-report-action-details"
                    >
                        {detailsOpen ? 'Hide details' : 'Show details'}
                        <IconChevronDown
                            className={cn('transition-transform duration-200', detailsOpen && 'rotate-180')}
                        />
                    </Button>
                </ItemFooter>
            )}
            {detailsOpen && (
                <ul className={cn('m-0 flex basis-full list-none flex-col gap-1.5 p-0', aboveLink)}>
                    {commits.map((commit) => {
                        const content = commit.content as CommitContent
                        return (
                            <li key={commit.id} className="flex items-baseline gap-2">
                                <Text size="xs" variant="muted" render={<span />} className="shrink-0 font-mono">
                                    {content.commit_sha.slice(0, 7)}
                                </Text>
                                <Text size="xs" render={<span />} className="min-w-0 flex-1 truncate font-mono">
                                    {content.message}
                                </Text>
                                <Text size="xs" variant="muted" render={<span />} className="shrink-0">
                                    <TZLabel time={commit.created_at} />
                                </Text>
                            </li>
                        )
                    })}
                </ul>
            )}
        </Item>
    )
}
