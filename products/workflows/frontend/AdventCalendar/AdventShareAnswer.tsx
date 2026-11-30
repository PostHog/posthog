import { IconCheck } from '@posthog/icons'

import type { AdventOption, AdventQuestion } from './adventContent'

export interface AdventShareAnswerProps {
    question: AdventQuestion
    answer: AdventOption
}

export function AdventShareAnswer({ question, answer }: AdventShareAnswerProps): JSX.Element {
    return (
        <li className="AdventShare__answer" data-attr="advent-door-pick">
            <span className="AdventShare__prompt">{question.prompt}</span>
            <span className="AdventShare__pick">
                <IconCheck className="AdventShare__check" />
                <span>{answer.label}</span>
            </span>
        </li>
    )
}
