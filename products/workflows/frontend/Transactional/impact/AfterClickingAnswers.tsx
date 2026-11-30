import { LemonTag, Link } from '@posthog/lemon-ui'

import { pluralize } from 'lib/utils/strings'
import { urls } from 'scenes/urls'

import { VERDICT_LABEL } from 'products/replay_vision/frontend/utils/observation'

import { AfterClickingNotice } from './AfterClickingNotice'
import { SCAN_QUESTION, SessionAnswer, SkippedSessions } from './afterClickingScanLogic'
import { AfterClickingSkips } from './AfterClickingSkips'

export function AfterClickingAnswers({
    answers,
    skipped,
    withoutAnswer,
    footnote,
}: {
    answers: SessionAnswer[]
    skipped: SkippedSessions
    withoutAnswer: number
    footnote: string
}): JSX.Element {
    return (
        <AfterClickingNotice title={SCAN_QUESTION}>
            {answers.map(({ sessionId, verdict, reasoning }) => (
                <div key={sessionId} className="flex flex-col gap-1 items-start border-t pt-2 w-full">
                    <LemonTag type={verdict === 'yes' ? 'highlight' : 'muted'}>{VERDICT_LABEL[verdict]}</LemonTag>
                    <span className="text-secondary text-sm whitespace-pre-wrap ph-no-capture">{reasoning}</span>
                    <Link to={urls.replaySingle(sessionId)} className="text-sm" data-attr="email-impact-watch">
                        Watch session
                    </Link>
                </div>
            ))}
            <AfterClickingSkips skipped={skipped} />
            {withoutAnswer > 0 && (
                <span className="text-secondary text-sm">{`No answer for ${pluralize(withoutAnswer, 'session', 'sessions')}.`}</span>
            )}
            <span className="text-secondary text-sm">{footnote}</span>
        </AfterClickingNotice>
    )
}
