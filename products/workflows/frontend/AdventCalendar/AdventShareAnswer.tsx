import { cn } from 'lib/utils/css-classes'

import type { AdventMark, AdventOption, AdventQuestion } from './adventContent'

export interface AdventShareAnswerProps {
    question: AdventQuestion
    answer: AdventOption
}

function AnswerMark({ mark }: { mark: AdventMark }): JSX.Element {
    return (
        <span
            className={cn('AdventShare__mark', mark.kind === 'portrait' && 'AdventShare__mark--portrait')}
            aria-hidden
        >
            {mark.kind === 'emoji' ? (
                <span className="AdventShare__emoji">{mark.emoji}</span>
            ) : (
                <img src={mark.image.src} alt="" decoding="async" draggable={false} />
            )}
        </span>
    )
}

export function AdventShareAnswer({ question, answer }: AdventShareAnswerProps): JSX.Element {
    return (
        <li className="AdventShare__answer" data-attr="advent-door-pick">
            <AnswerMark mark={answer.mark} />
            <span className="AdventShare__answer-text">
                <span className="AdventShare__prompt">{question.prompt}</span>
                <span className="AdventShare__pick">{answer.label}</span>
            </span>
        </li>
    )
}
