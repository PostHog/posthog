import { useActions, useValues } from 'kea'

import { LemonBanner, LemonButton, LemonCard, LemonSkeleton, LemonSwitch } from '@posthog/lemon-ui'

import { SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'

import { SurveyMemberResults } from '../components/SurveyMemberResults'
import { SurveyRespondQuestion } from '../components/SurveyRespondQuestion'
import { SurveyRespondLogicProps, surveyRespondLogic } from '../surveyRespondLogic'

export const scene: SceneExport<SurveyRespondLogicProps> = {
    component: SurveyRespond,
    logic: surveyRespondLogic,
    paramsToProps: ({ params: { id } }) => ({ id }),
}

export function SurveyRespond({ id }: SurveyRespondLogicProps): JSX.Element {
    const logic = surveyRespondLogic({ id })
    const {
        survey,
        state,
        questions,
        respondableLoading,
        loadFailed,
        results,
        resultsLoading,
        answers,
        anonymous,
        respondentChooses,
        willBeAnonymous,
        canRespond,
        submitting,
        submitDisabledReason,
    } = useValues(logic)
    const { setAnswer, setAnonymous, submitResponse, loadRespondable } = useActions(logic)

    if (!survey) {
        return (
            <SceneContent>
                {loadFailed && !respondableLoading ? (
                    <LemonBanner type="error" action={{ children: 'Try again', onClick: loadRespondable }}>
                        Couldn't load this survey. Check the link, or try again.
                    </LemonBanner>
                ) : (
                    <LemonSkeleton className="h-40" />
                )}
            </SceneContent>
        )
    }

    return (
        <SceneContent>
            <SceneTitleSection
                name={survey.name}
                description={survey.description || undefined}
                resourceType={{ type: 'survey' }}
            />
            <div className="flex flex-col gap-4 max-w-160">
                {!state ? (
                    <LemonBanner type="info">
                        This survey is not limited to project members. Use its hosted link to respond.
                    </LemonBanner>
                ) : null}

                {state && !state.is_running ? (
                    <LemonBanner type="info">This survey is not taking responses.</LemonBanner>
                ) : null}

                {canRespond ? (
                    // The class keeps the answers out of autocapture and session replay, which belong to the signed-in user.
                    <LemonCard hoverEffect={false} className="ph-no-capture flex flex-col gap-4">
                        {questions.map((question) => (
                            <SurveyRespondQuestion
                                key={question.id}
                                question={question}
                                answer={answers[question.id ?? '']}
                                onChange={(answer) => setAnswer(question.id ?? '', answer)}
                            />
                        ))}
                        {respondentChooses ? (
                            <LemonSwitch
                                checked={anonymous}
                                onChange={setAnonymous}
                                label="Respond anonymously"
                                bordered
                                data-attr="survey-respond-anonymous-toggle"
                            />
                        ) : null}
                        <p className="text-secondary m-0">
                            {willBeAnonymous
                                ? 'Your response is stored without your name. PostHog only records that you responded, so that nobody responds twice. Avoid details in written answers that could identify you.'
                                : 'Your response is stored with your name.'}
                        </p>
                        <LemonButton
                            type="primary"
                            onClick={submitResponse}
                            loading={submitting}
                            disabledReason={submitDisabledReason}
                            className="self-start"
                            data-attr="survey-respond-submit"
                        >
                            Submit response
                        </LemonButton>
                    </LemonCard>
                ) : null}

                {state?.has_responded && !canRespond ? (
                    <LemonBanner type="success">You have responded to this survey.</LemonBanner>
                ) : null}

                {state && (state.has_responded || state.can_manage) ? (
                    <LemonCard hoverEffect={false} className="flex flex-col gap-3">
                        <div className="flex justify-between gap-2">
                            <h3 className="m-0">Results</h3>
                            <span className="text-secondary">
                                <span translate="no">{state.respondent_count}</span>{' '}
                                {state.respondent_count === 1 ? 'person' : 'people'} responded
                            </span>
                        </div>
                        {results ? (
                            <SurveyMemberResults results={results} />
                        ) : resultsLoading ? (
                            <LemonSkeleton className="h-20" />
                        ) : (
                            <LemonBanner type="error">
                                Couldn't load the results. Reload the page to try again.
                            </LemonBanner>
                        )}
                    </LemonCard>
                ) : null}
            </div>
        </SceneContent>
    )
}
