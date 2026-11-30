import { FEATURE_FLAGS } from 'lib/constants'

import { AccessControlLevel, AccessControlResourceType, AppContext } from '~/types'

const CTA_FLAG = FEATURE_FLAGS.WORKFLOWS_ADVENT_CALENDAR_CTA
const EMAILS_FLAG = FEATURE_FLAGS.WORKFLOWS_TRANSACTIONAL_EMAIL_API

interface Visit {
    arm?: string | boolean
    flagsAnswered?: boolean
    workflowAccess?: AccessControlLevel
    sendsEmails?: boolean
}

interface Page {
    label: () => string | null
    path: () => string | null
    click: () => void
    sent: (event: string) => Record<string, any>[]
}

const unmountPages: (() => void)[] = []

function visitCalendar({
    arm,
    flagsAnswered = true,
    workflowAccess = AccessControlLevel.Editor,
    sendsEmails = true,
}: Visit): Page {
    window.POSTHOG_APP_CONTEXT = {
        ...window.POSTHOG_APP_CONTEXT,
        resource_access_control: { [AccessControlResourceType.Workflow]: workflowAccess },
    } as AppContext
    let page: Page | undefined
    jest.isolateModules(() => {
        const { createElement }: typeof import('react') = require('react')
        const rtl: typeof import('@testing-library/react/pure') = require('@testing-library/react/pure')
        const posthog = require('posthog-js').default
        const { initKeaTests }: typeof import('~/test/init') = require('~/test/init')
        const { featureFlagLogic }: typeof import('lib/logic/featureFlagLogic') = require('lib/logic/featureFlagLogic')
        const { AdventCtaButton }: typeof import('./AdventCtaButton') = require('./AdventCtaButton')

        posthog.getFeatureFlagResult.mockReturnValue(flagsAnswered ? { key: CTA_FLAG, enabled: true } : undefined)
        initKeaTests()
        featureFlagLogic.actions.setFeatureFlags([], {
            [EMAILS_FLAG]: sendsEmails,
            ...(arm === undefined ? {} : { [CTA_FLAG]: arm }),
        })
        const { container, unmount } = rtl.render(createElement(AdventCtaButton))
        unmountPages.push(unmount)
        const button = (): HTMLElement | null => container.querySelector('[data-attr="advent-cta"]')
        page = {
            label: () => button()?.textContent ?? null,
            path: () =>
                button()
                    ?.getAttribute('href')
                    ?.replace(/^\/project\/\d+/, '') ?? null,
            click: () => rtl.fireEvent.click(button() as HTMLElement),
            sent: (event) =>
                (posthog.capture as jest.Mock).mock.calls
                    .filter(([name]) => name === event)
                    .map(([, properties]) => properties),
        }
    })
    return page as Page
}

const exposure = (arm: string): Record<string, any> => ({ $feature_flag: CTA_FLAG, $feature_flag_response: arm })

describe('AdventCtaButton', () => {
    afterEach(() => {
        unmountPages.splice(0).forEach((unmount) => unmount())
    })

    it.each([
        ['control', 'Discover workflows', '/workflows'],
        ['create', 'Create workflow', '/workflows/new/workflow'],
        ['emails', 'Send emails with PostHog', '/transactional'],
    ])('shows the %s arm with its label and destination, and counts the visitor in it', (arm, label, path) => {
        const page = visitCalendar({ arm })

        expect([page.label(), page.path(), page.sent('$feature_flag_called')]).toEqual([label, path, [exposure(arm)]])
    })

    it.each<[string, Visit]>([
        ['no flag', {}],
        ['the flag off', { arm: false }],
        ['an arm this build does not know', { arm: 'retired' }],
        ['flags blocked or still loading', { arm: 'create', flagsAnswered: false }],
        ['no access to create workflows', { arm: 'create', workflowAccess: AccessControlLevel.Viewer }],
        ['no access to transactional email', { arm: 'emails', sendsEmails: false }],
        ['an open arm while another arm is closed', { arm: 'create', sendsEmails: false }],
    ])('with %s, shows the control button and counts the visitor in no arm', (_, visit) => {
        const page = visitCalendar(visit)

        expect([page.label(), page.path(), page.sent('$feature_flag_called')]).toEqual([
            'Discover workflows',
            '/workflows',
            [],
        ])
    })

    it('sends one click event with the variant for each click', () => {
        const page = visitCalendar({ arm: 'emails' })

        page.click()
        page.click()

        expect(page.sent('workflows advent cta clicked')).toEqual([
            { variant: 'emails', has_workflows: null },
            { variant: 'emails', has_workflows: null },
        ])
    })
})
