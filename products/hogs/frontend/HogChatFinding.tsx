import './hogChatEvent.scss'

import type { ReactNode } from 'react'

import { IconTarget, IconTrending } from '@posthog/icons'

import { QuillAssistantBubble, QuillAssistantMarkdown } from 'products/posthog_ai/frontend/api/primitives'

import type { HogNeedApi } from './generated/api.schemas'
import type { HogChatEvent } from './hogChatEvent'
import { HogChatEventLabel } from './HogChatEventLabel'
import { HogChatEvidence } from './HogChatEvidence'
import { hogUrl } from './hogSections'
import { HogShowDetails } from './HogShowDetails'

const IDEAS: Record<string, string> = {
    look_deeper: 'Suggested check',
    change_product: 'Suggested change',
    ask_person: 'Question',
}

export function HogChatFinding({
    id,
    hog,
    event,
    need,
    showGoal,
    resultOf,
    next,
    research,
}: {
    id: string
    hog: string
    event: Extract<HogChatEvent, { kind: 'finding' }>
    need?: HogNeedApi
    showGoal: boolean
    resultOf?: string
    next?: ReactNode
    research?: ReactNode
}): JSX.Element {
    const { finding, goal, measured } = event
    const gap = !event.proposal && finding.idea?.gap_label
    const route = !next && !research && finding.route_reason
    const result = finding.research_result?.details
    const asked = need?.status === 'open' ? need.details?.trim() : ''
    const reasoning = finding.details?.trim()
    const detailed = !!(asked || reasoning || result || gap) || finding.evidence.length > 0
    const prose = [finding.finding, finding.cause].filter(Boolean).join('\n\n')
    return (
        <div className="HogsChatEvent">
            {!measured && showGoal && goal && (
                <HogChatEventLabel
                    icon={<IconTarget aria-hidden />}
                    subject={goal.insight.name || goal.text}
                    to={hogUrl(hog, 'mission', goal.id)}
                />
            )}
            <QuillAssistantBubble>
                <QuillAssistantMarkdown content={prose} id={id} />
                {finding.not_proven && <p className="HogsChatFinding__unknown">{finding.not_proven}</p>}
            </QuillAssistantBubble>
            {measured && (
                <HogChatEventLabel
                    icon={<IconTrending aria-hidden />}
                    subject={`Result of “${measured.step}”`}
                    to={resultOf}
                />
            )}
            {detailed && (
                <HogShowDetails attr={result ? 'hogs-research-details' : 'hogs-finding-details'}>
                    {asked && <QuillAssistantMarkdown content={asked} id={`${id}-asked`} />}
                    {reasoning && <QuillAssistantMarkdown content={reasoning} id={`${id}-reasoning`} />}
                    {result && (
                        <>
                            <p className="HogsDetails__note">
                                The task wrote these details. Its numbers are not verified.
                            </p>
                            <QuillAssistantMarkdown content={result} id={`${id}-details`} />
                        </>
                    )}
                    {gap && <p className="HogsDetails__note">{gap}</p>}
                    <HogChatEvidence finding={finding} />
                </HogShowDetails>
            )}
            {next}
            {research && !next && (
                <div className="HogsChatFinding__next">
                    <p>Follow-up check</p>
                    {research}
                </div>
            )}
            {route && (
                <p className="HogsChatFinding__route">
                    {finding.idea?.step && (
                        <>
                            {IDEAS[finding.idea.kind] ?? 'Suggested step'}: {finding.idea.step}
                            {/[.?!]$/.test(finding.idea.step) ? ' ' : '. '}
                        </>
                    )}
                    {route}
                </p>
            )}
        </div>
    )
}
