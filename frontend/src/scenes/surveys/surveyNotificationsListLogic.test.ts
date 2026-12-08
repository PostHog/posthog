import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { HogFunctionType, PropertyFilterType, PropertyOperator, SurveyEventName, SurveyEventProperties } from '~/types'

import { surveyNotificationsListLogic } from './surveyNotificationsListLogic'

const LIVE_SURVEY_ID = 'live-survey'
const DELETED_SURVEY_ID = 'deleted-survey'

function surveySentNotification(id: string, surveyId: string | null): Partial<HogFunctionType> {
    return {
        id,
        name: id,
        type: 'destination',
        enabled: true,
        deleted: false,
        filters: {
            events: [
                {
                    id: SurveyEventName.SENT,
                    type: 'events',
                    properties: surveyId
                        ? [
                              {
                                  key: SurveyEventProperties.SURVEY_ID,
                                  type: PropertyFilterType.Event,
                                  value: surveyId,
                                  operator: PropertyOperator.Exact,
                              },
                          ]
                        : [],
                },
            ],
        },
    }
}

describe('surveyNotificationsListLogic', () => {
    let logic: ReturnType<typeof surveyNotificationsListLogic.build>

    beforeEach(() => {
        useMocks({
            get: {
                '/api/environments/:team_id/hog_functions/': {
                    count: 3,
                    next: null,
                    results: [
                        surveySentNotification('for-live-survey', LIVE_SURVEY_ID),
                        surveySentNotification('for-deleted-survey', DELETED_SURVEY_ID),
                        surveySentNotification('for-all-surveys', null),
                    ],
                },
                '/api/projects/:team_id/surveys/': {
                    count: 1,
                    next: null,
                    results: [
                        {
                            id: LIVE_SURVEY_ID,
                            name: 'Live survey',
                            archived: false,
                            created_at: '2026-01-01T00:00:00Z',
                        },
                    ],
                },
            },
        })
        initKeaTests()
        logic = surveyNotificationsListLogic()
    })

    afterEach(() => {
        logic.unmount()
    })

    it('lists notifications for existing surveys and for all surveys, but not for deleted surveys', async () => {
        await expectLogic(logic, () => {
            logic.mount()
        })
            .toDispatchActionsInAnyOrder(['loadNotificationsSuccess', 'loadKnownSurveysSuccess'])
            .toMatchValues({
                notifications: [
                    expect.objectContaining({ id: 'for-live-survey' }),
                    expect.objectContaining({ id: 'for-all-surveys' }),
                ],
            })
    })
})
