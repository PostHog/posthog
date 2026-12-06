import { LemonButton, LemonCheckbox, LemonInput, LemonLabel, LemonTextArea } from '@posthog/lemon-ui'

import { LemonRadio } from 'lib/lemon-ui/LemonRadio'

import type { SurveyQuestionInputSchemaApi } from '../../generated/api.schemas'
import { DraftAnswer, ratingRange } from '../answers'

export interface SurveyRespondQuestionProps {
    question: SurveyQuestionInputSchemaApi
    answer: DraftAnswer | undefined
    onChange: (answer: DraftAnswer) => void
}

export function SurveyRespondQuestion({ question, answer, onChange }: SurveyRespondQuestionProps): JSX.Element {
    const text = typeof answer === 'string' ? answer : ''
    const selected = Array.isArray(answer) ? answer : []
    const choices = 'choices' in question ? question.choices : []
    const hasOpenChoice = 'hasOpenChoice' in question && !!question.hasOpenChoice
    const fixedChoices = hasOpenChoice ? choices.slice(0, -1) : choices
    const openChoiceLabel = hasOpenChoice ? choices[choices.length - 1] : null
    const openChoiceText = selected.find((value) => !fixedChoices.includes(value)) ?? ''

    return (
        <div className="flex flex-col gap-2">
            <LemonLabel>
                {question.question}
                {question.optional ? <span className="text-secondary font-normal">Optional</span> : null}
            </LemonLabel>
            {question.description ? <p className="text-secondary m-0">{question.description}</p> : null}

            {question.type === 'open' ? (
                <LemonTextArea value={text} onChange={onChange} maxLength={4000} minRows={3} />
            ) : null}

            {question.type === 'rating' ? (
                <div className="flex flex-col gap-1">
                    <div className="flex flex-wrap gap-1">
                        {ratingRange(question.scale).map((rating) => (
                            <LemonButton
                                key={rating}
                                type={text === String(rating) ? 'primary' : 'secondary'}
                                size="small"
                                onClick={() => onChange(String(rating))}
                                aria-pressed={text === String(rating)}
                            >
                                {rating}
                            </LemonButton>
                        ))}
                    </div>
                    {question.lowerBoundLabel || question.upperBoundLabel ? (
                        <div className="flex justify-between text-secondary text-xs">
                            <span>{question.lowerBoundLabel}</span>
                            <span>{question.upperBoundLabel}</span>
                        </div>
                    ) : null}
                </div>
            ) : null}

            {question.type === 'single_choice' ? (
                <>
                    <LemonRadio
                        value={fixedChoices.includes(text) ? text : undefined}
                        onChange={onChange}
                        options={fixedChoices.map((choice) => ({ value: choice, label: choice }))}
                        aria-label={question.question}
                    />
                    {openChoiceLabel ? (
                        <LemonInput
                            value={fixedChoices.includes(text) ? '' : text}
                            onChange={onChange}
                            placeholder={openChoiceLabel}
                            maxLength={4000}
                        />
                    ) : null}
                </>
            ) : null}

            {question.type === 'multiple_choice' ? (
                <>
                    {fixedChoices.map((choice) => (
                        <LemonCheckbox
                            key={choice}
                            label={choice}
                            checked={selected.includes(choice)}
                            onChange={(checked) =>
                                onChange(checked ? [...selected, choice] : selected.filter((value) => value !== choice))
                            }
                        />
                    ))}
                    {openChoiceLabel ? (
                        <LemonInput
                            value={openChoiceText}
                            onChange={(value) =>
                                onChange([...selected.filter((item) => fixedChoices.includes(item)), value])
                            }
                            placeholder={openChoiceLabel}
                            maxLength={4000}
                        />
                    ) : null}
                </>
            ) : null}
        </div>
    )
}
