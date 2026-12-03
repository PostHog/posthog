import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type {
    SignalScoutConfigApi,
    SlackScoutChannelSourceApi,
    SlackScoutGoalEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { scoutFleetLogic } from './scoutFleetLogic'
import { slackChannelScoutLogic } from './slackChannelScoutLogic'

const SOURCES: SlackScoutChannelSourceApi[] = [
    {
        id: 'source-a',
        label: 'support',
        channels: [
            { id: 'C01', name: 'bugs', table_name: 'slack.c01' },
            { id: 'C02', name: 'feedback', table_name: 'slack.c02' },
            { id: 'C03', name: 'random', table_name: 'slack.c03' },
        ],
    },
    {
        id: 'source-b',
        label: 'Connected Mar 5, 2026',
        channels: [
            { id: 'C01', name: 'bugs', table_name: 'slack.b_c01' },
            { id: 'C02', name: 'feedback', table_name: null },
        ],
    },
]

const CREATED_SCOUT = { id: 'config-new', skill_name: 'slack-bugs-scout' } as SignalScoutConfigApi

describe('slackChannelScoutLogic', () => {
    let logic: ReturnType<typeof slackChannelScoutLogic.build>
    let scoutConfigs: SignalScoutConfigApi[]
    let chatRequests: unknown[]

    beforeEach(async () => {
        scoutConfigs = []
        chatRequests = []
        useMocks({
            get: {
                '/api/projects/:team_id/signals/slack_channel_scouts/channels/': { sources: SOURCES },
                '/api/projects/:team_id/signals/scout/configs/': () => [200, scoutConfigs],
            },
            post: {
                '/api/projects/:team_id/signals/slack_channel_scouts/': () => {
                    scoutConfigs = [CREATED_SCOUT]
                    return [201, { created: true, skill_name: CREATED_SCOUT.skill_name }]
                },
                '/api/projects/:team_id/signals/scout/chat_tasks/': async ({ request }) => {
                    chatRequests.push(await request.json())
                    return [201, { task_id: 'task-1' }]
                },
            },
        })
        initKeaTests()
        logic = slackChannelScoutLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    })

    afterEach(() => {
        logic.unmount()
    })

    it('keeps only the picked channels that the new source has synced when the source changes', async () => {
        logic.actions.openSlackScoutModal()
        logic.actions.setSlackScoutValue('channel_ids', ['C01', 'C02', 'C03'])

        logic.actions.pickSlackScoutSource('source-b')

        expect(logic.values.slackScout).toMatchObject({ source_id: 'source-b', channel_ids: ['C01'] })
    })

    it('refreshes the mounted scout fleet after a create, so the new scout page can find the scout', async () => {
        const fleet = scoutFleetLogic()
        fleet.mount()
        await expectLogic(fleet).toFinishAllListeners()
        expect(fleet.values.scoutConfigs).toEqual([])

        logic.actions.openSlackScoutModal()
        logic.actions.setSlackScoutValues({ display_name: 'Bugs scout', channel_ids: ['C01'] })
        logic.actions.submitSlackScout()
        await expectLogic(logic).toDispatchActions(['submitSlackScoutSuccess'])
        await expectLogic(fleet).toFinishAllListeners()

        expect(fleet.values.scoutConfigs?.map((config) => config.skill_name)).toEqual([CREATED_SCOUT.skill_name])
        fleet.unmount()
    })

    it('starts the authoring chat on the picked channels and closes the form', async () => {
        logic.actions.openSlackScoutModal()
        logic.actions.setSlackScoutValues({
            channel_ids: ['C01', 'C02'],
            steer: '  Billing questions  ',
            run_cron_schedule: '0 9 * * 1-5',
        })

        await expectLogic(logic, () => logic.actions.buildSlackScoutWithAgent()).toDispatchActions([
            'startScoutChatTaskSuccess',
        ])

        expect(chatRequests).toEqual([
            {
                chat_type: 'author_scout',
                slack_channels: {
                    source_id: 'source-a',
                    channel_ids: ['C01', 'C02'],
                    steer: 'Billing questions',
                    run_cron_schedule: '0 9 * * 1-5',
                },
            },
        ])
        expect(logic.values.isSlackScoutModalOpen).toBe(false)
    })

    it.each([
        ['problems', '', undefined],
        ['highlights', '', undefined],
        ['custom', '  ', 'Describe what the scout should look for'],
        ['custom', 'Mentions of a competitor', undefined],
    ])('with the %s goal and focus %j, the focus error is %s', (goal, steer, error) => {
        logic.actions.openSlackScoutModal()
        logic.actions.setSlackScoutValues({ goal: goal as SlackScoutGoalEnumApi, steer })

        expect(logic.values.slackScoutValidationErrors.steer).toEqual(error)
    })
})
