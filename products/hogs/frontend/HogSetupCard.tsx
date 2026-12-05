import './hogSetup.scss'
import './hogGoalTrend.scss'

import { useActions, useAsyncActions, useValues } from 'kea'
import { type ReactNode, useState } from 'react'

import { IconArrowUpRight, IconCheckCircle, IconGraph, IconX } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Card,
    CardContent,
    CardDescription,
    CardFooter,
    CardHeader,
    CardTitle,
    Checkbox,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import type { InsightShortId } from '~/types'

import type { HogSetupSelectionsApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'
import { DIRECTION_LABELS, goalDirection } from './hogGoalTrend'
import { hogUrl } from './hogSections'
import {
    allSelected,
    type SetupEntry,
    type SetupGroup,
    type SetupProposal,
    setupDoneText,
    setupSummary,
} from './hogSetup'
import { HogSetupClampText } from './HogSetupClampText'
import { hogsLogic } from './hogsLogic'
import { HogSourceIcon } from './HogSourceIcon'
import { sourceKindLabel, sourceServiceLabel, sourceTarget } from './hogSourceTypes'

interface SetupRow {
    text: string
    detail?: ReactNode
}

const GROUP_TITLES: Record<SetupGroup, string> = {
    goals: 'Goals',
    sources: 'Sources',
    facts: 'Facts',
    scouts: 'Scouts',
}

function factSource(fact: SetupProposal['facts'][number]): ReactNode {
    if (fact.source_url) {
        return (
            <LinkPrimitive className="HogsSetup__link" to={fact.source_url} target="_blank">
                <span>{fact.source_label || fact.source_url}</span>
            </LinkPrimitive>
        )
    }
    return fact.source_label ? <span>{fact.source_label}</span> : undefined
}

function setupRows(proposal: SetupProposal, project: number, prefix: string): Record<SetupGroup, SetupRow[]> {
    return {
        goals: proposal.goals.map((goal) => {
            const direction = goalDirection(goal.better_when)
            return {
                text: goal.text,
                detail: (
                    <span className="HogsSetup__goalMeta">
                        <LinkPrimitive
                            className="HogsSetup__link"
                            to={urls.insightView(goal.insight.short_id as InsightShortId)}
                            target="_blank"
                            data-attr="hogs-setup-goal-insight"
                        >
                            <IconGraph />
                            <span>{goal.insight.name}</span>
                        </LinkPrimitive>
                        <span className="HogsSetup__direction">
                            <IconArrowUpRight className={direction === 'down' ? 'HogsGoalArrowDown' : undefined} />
                            {DIRECTION_LABELS[direction]}
                        </span>
                    </span>
                ),
            }
        }),
        sources: proposal.sources.map((source) => {
            const target = sourceTarget(source, project)
            const kind = `${sourceServiceLabel(source)} ${sourceKindLabel(source).toLowerCase()}`
            return {
                text: source.label,
                detail: target ? (
                    <LinkPrimitive
                        className="HogsSetup__link"
                        to={target.to}
                        target="_blank"
                        data-attr="hogs-setup-source"
                    >
                        <HogSourceIcon connection={source.connection} />
                        <span>{kind}</span>
                    </LinkPrimitive>
                ) : (
                    <span className="HogsSetup__link">
                        <HogSourceIcon connection={source.connection} />
                        <span>{kind}</span>
                    </span>
                ),
            }
        }),
        facts: proposal.facts.map((fact) => ({ text: fact.text, detail: factSource(fact) })),
        scouts: proposal.scouts.map((scout, index) => ({
            text: scout.name,
            detail: (
                <HogSetupClampText id={`${prefix}-scouts-${index}-instructions`} lines={2}>
                    {scout.instructions}
                </HogSetupClampText>
            ),
        })),
    }
}

function withIndex(selection: HogSetupSelectionsApi, group: SetupGroup, index: number, on: boolean): number[] {
    const rest = selection[group].filter((picked) => picked !== index)
    return on ? [...rest, index].sort((a, b) => a - b) : rest
}

export function HogSetupCard({
    project,
    hog,
    entry,
}: {
    project: number
    hog: string
    entry: SetupEntry
}): JSX.Element {
    const { thread, proposal, result } = entry
    const version = thread.review_version
    const commandLogic = hogCommandLogic({ project, hog, intent: `setup/${thread.id}/${version}` })
    const { busy, error } = useValues(commandLogic)
    const { runCommand } = useAsyncActions(commandLogic)
    const { refresh } = useActions(hogsLogic({ project }))
    const [picked, setPicked] = useState<{ version: number; selection: HogSetupSelectionsApi } | null>(null)
    const [pending, setPending] = useState<'approve' | 'dismiss' | null>(null)
    const [proposedAgain, setProposedAgain] = useState(false)

    if (!proposal) {
        const approved = !!result?.approved
        const showMission = approved && !!result && setupSummary(result.added) !== ''
        const canProposeAgain = !approved && !proposedAgain
        const proposeAgain = async (): Promise<void> => {
            const sent = await runCommand({
                kind: 'Chat',
                message_id: crypto.randomUUID(),
                task_id: crypto.randomUUID(),
                text: 'Propose a setup again.',
            })
            setProposedAgain(!!sent)
        }
        return (
            <div className="HogsSetupDone" role="status" data-approved={approved ? '' : undefined}>
                {approved ? <IconCheckCircle /> : <IconX />}
                <span>
                    {setupDoneText(result)}
                    {showMission && (
                        <>
                            {' '}
                            <LinkPrimitive
                                className="HogsSetupDone__link"
                                to={hogUrl(hog, 'mission')}
                                data-attr="hogs-setup-open-mission"
                            >
                                Open mission and goals
                            </LinkPrimitive>
                        </>
                    )}
                    {canProposeAgain && (
                        <>
                            {' '}
                            <Button
                                variant="link-muted"
                                size="inline"
                                disabled={busy}
                                data-attr="hogs-setup-propose-again"
                                onClick={proposeAgain}
                            >
                                Propose again
                            </Button>
                        </>
                    )}
                    {error && ` ${error}`}
                </span>
            </div>
        )
    }

    const selection = picked?.version === version ? picked.selection : allSelected(proposal)
    const rows = setupRows(proposal, project, thread.id)
    const groups = (Object.keys(GROUP_TITLES) as SetupGroup[]).filter((group) => rows[group].length > 0)
    const checkedCount = groups.reduce((sum, group) => sum + selection[group].length, 0)
    const totalCount = groups.reduce((sum, group) => sum + rows[group].length, 0)
    const toggle = (group: SetupGroup, index: number, on: boolean): void =>
        setPicked({ version, selection: { ...selection, [group]: withIndex(selection, group, index, on) } })

    const decide = async (kind: 'approve' | 'dismiss'): Promise<void> => {
        setPending(kind)
        if (kind === 'approve') {
            await runCommand({ kind: 'ApproveSetup', thread: thread.id, expected_review: version, accepted: selection })
        } else {
            await runCommand({ kind: 'DismissSetup', thread: thread.id, expected_review: version })
        }
        setPending(null)
    }

    return (
        <Card className="HogsSetup" aria-labelledby={`${thread.id}-setup-title`}>
            <CardHeader>
                <CardTitle id={`${thread.id}-setup-title`}>Proposed setup</CardTitle>
                {proposal.summary && <CardDescription>{proposal.summary}</CardDescription>}
            </CardHeader>
            <CardContent className="HogsSetup__groups">
                {groups.length === 0 && <p className="HogsSetup__empty">The Hog found nothing to add yet.</p>}
                {groups.map((group) => (
                    <fieldset key={group} className="HogsSetup__group" disabled={busy}>
                        <legend>
                            {GROUP_TITLES[group]}
                            <small>
                                {selection[group].length === rows[group].length
                                    ? rows[group].length
                                    : `${selection[group].length} of ${rows[group].length}`}
                            </small>
                        </legend>
                        <ul>
                            {rows[group].map((row, index) => {
                                const id = `${thread.id}-${group}-${index}`
                                return (
                                    <li key={id} className="HogsSetup__item">
                                        <Checkbox
                                            id={id}
                                            checked={selection[group].includes(index)}
                                            disabled={busy}
                                            data-attr={`hogs-setup-${group}-toggle`}
                                            onCheckedChange={(next) => toggle(group, index, next === true)}
                                        />
                                        <div className="HogsSetup__text">
                                            <HogSetupClampText id={`${id}-text`} lines={3} labelFor={id}>
                                                {row.text}
                                            </HogSetupClampText>
                                            {row.detail && <div className="HogsSetup__detail">{row.detail}</div>}
                                        </div>
                                    </li>
                                )
                            })}
                        </ul>
                    </fieldset>
                ))}
                {error && (
                    <Callout tone="destructive" role="alert">
                        <CalloutIcon />
                        <CalloutContent>
                            <CalloutDescription>{error}</CalloutDescription>
                        </CalloutContent>
                        <CalloutActions>
                            <Button size="sm" variant="outline" onClick={refresh} data-attr="hogs-setup-reload">
                                Reload proposal
                            </Button>
                        </CalloutActions>
                    </Callout>
                )}
            </CardContent>
            <CardFooter className="HogsSetup__footer">
                <span className="HogsSetup__note">
                    {checkedCount === totalCount
                        ? 'Nothing is saved until you approve.'
                        : `${checkedCount} of ${totalCount} items will be added.`}
                </span>
                <div className="HogsSetup__actions">
                    <Button
                        variant="outline"
                        loading={pending === 'dismiss'}
                        disabled={busy && pending !== 'dismiss'}
                        data-attr="hogs-setup-dismiss"
                        onClick={() => void decide('dismiss')}
                    >
                        Not now
                    </Button>
                    <Button
                        variant="primary"
                        loading={pending === 'approve'}
                        disabled={busy && pending !== 'approve'}
                        disabledReason={checkedCount === 0 ? 'Check at least one item to approve' : undefined}
                        data-attr="hogs-setup-approve"
                        onClick={() => void decide('approve')}
                    >
                        Approve setup
                    </Button>
                </div>
            </CardFooter>
        </Card>
    )
}
