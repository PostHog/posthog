import './hogChatEvent.scss'

import type { ReactNode } from 'react'

import { IconCheck, IconMinus, IconX } from '@posthog/icons'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type {
    HogChatModelApi,
    HogCommandApi,
    HogGoalProposalApi,
    HogNeedApi,
    HogTopicStateApi,
} from './generated/api.schemas'
import { HogChatNeed } from './HogChatNeed'
import { HogChatTasks } from './HogChatTasks'
import { HogClampText } from './HogClampText'
import { closureLabel } from './hogNeedKind'
import { hogUrl } from './hogSections'

const STALE: HogNeedApi = {
    id: '',
    kind: 'proposal',
    question: '',
    status: 'closed',
    source: '',
    opened_at: '',
    options: [],
}

export function HogChatProposal({
    hog,
    proposal,
    need,
    state,
    live,
    models,
    busy,
    error,
    resultMessage,
    replying,
    bare,
    aside,
    onCommand,
    onReply,
}: {
    hog: string
    proposal: HogGoalProposalApi
    need?: HogNeedApi
    state: HogTopicStateApi
    live: ReadonlySet<string>
    models: HogChatModelApi[]
    busy: boolean
    error?: string | null
    resultMessage?: string
    replying: boolean
    bare?: boolean
    aside?: ReactNode
    onCommand: (command: HogCommandApi) => void
    onReply: () => void
}): JSX.Element {
    const task = proposal.task_id ? state.tasks.find((row) => row.id === proposal.task_id) : undefined
    if (proposal.status === 'open') {
        return (
            <HogChatNeed
                hog={hog}
                need={need ?? { ...STALE, id: proposal.id, source: proposal.id }}
                state={state}
                live={live}
                models={models}
                busy={busy}
                error={error}
                title={proposal.step}
                detail={proposal.gap_label || undefined}
                replying={replying}
                bare={bare}
                aside={aside}
                onCommand={onCommand}
                onReply={onReply}
            />
        )
    }
    const closedBy = closureLabel(need?.closure) ?? (proposal.status === 'closed' ? 'Closed' : undefined)
    if (closedBy) {
        return (
            <div className="HogsChatProposal--resolved" data-attr="hogs-proposal-closed">
                <p className="HogsChatProposal__resolved">
                    <IconMinus aria-hidden />
                    <span className="HogsChatNeed__lines">
                        <span className="HogsChatNeed__question">{proposal.step}</span>
                        <span>
                            {need?.closure
                                ? `${closedBy} · ${need.closure.reason}`
                                : `${closedBy} · The task did not start.`}
                        </span>
                    </span>
                </p>
            </div>
        )
    }
    const declined = proposal.status === 'declined'
    const reported = !declined && !proposal.build_result && resultMessage
    if (task && !declined && !reported) {
        return (
            <div className="HogsChatProposal--resolved">
                <p className="HogsChatProposal__resolved" data-attr="hogs-proposal-approved">
                    <IconCheck aria-hidden />
                    <span>{['Approved.', proposal.gap_label].filter(Boolean).join(' ')}</span>
                </p>
                <HogChatTasks hog={hog} tasks={[task]} live={live} state={state} />
            </div>
        )
    }
    return (
        <div className="HogsChatProposal--resolved">
            <div className="HogsChatProposal__resolved">
                {declined ? <IconX aria-hidden /> : <IconCheck aria-hidden />}
                <div className="HogsChatNeed__lines">
                    {declined ? (
                        <span className="HogsChatNeed__question">{proposal.step}</span>
                    ) : (
                        <HogClampText
                            text={proposal.step}
                            lines={2}
                            className="HogsChatProposal__step"
                            attr="hogs-proposal-step-more"
                        />
                    )}
                    {!declined && proposal.gap_label && <span>{proposal.gap_label}</span>}
                    <span>
                        {need?.resolution?.message ??
                            (declined ? 'You declined this task.' : 'You approved this task.')}
                        {reported && (
                            <>
                                {' '}
                                <LinkPrimitive to={hogUrl(hog, 'chat', resultMessage)}>See the result</LinkPrimitive>
                            </>
                        )}
                    </span>
                </div>
            </div>
        </div>
    )
}
