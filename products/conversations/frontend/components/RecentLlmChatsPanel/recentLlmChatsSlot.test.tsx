import { AccessControlLevel, AccessControlResourceType, AppContext } from '~/types'

import { recentLlmChatsSlot } from './recentLlmChatsSlot'

const PERSON_ID = '018f2c1e-0000-7000-8000-000000000001'

describe('recentLlmChatsSlot', () => {
    let priorAppContext: AppContext | undefined

    beforeEach(() => {
        priorAppContext = window.POSTHOG_APP_CONTEXT
    })

    afterEach(() => {
        window.POSTHOG_APP_CONTEXT = priorAppContext
    })

    test.each([
        ['a viewer with a linked person sees the chats', AccessControlLevel.Viewer, PERSON_ID, true, undefined],
        [
            'a ticket with no linked person has nothing to show',
            AccessControlLevel.Viewer,
            undefined,
            false,
            'This ticket has no linked person.',
        ],
        [
            'a viewer without AI observability access gets no widget to retry',
            AccessControlLevel.None,
            PERSON_ID,
            false,
            "You don't have access to AI observability in this project.",
        ],
    ])('%s', (_name, access, personId, hasContent, unavailableReason) => {
        window.POSTHOG_APP_CONTEXT = {
            ...priorAppContext,
            resource_access_control: {
                ...priorAppContext?.resource_access_control,
                [AccessControlResourceType.LlmAnalytics]: access,
            },
        } as AppContext

        const slot = recentLlmChatsSlot(personId)

        expect(slot.content !== null).toBe(hasContent)
        if (unavailableReason) {
            expect(slot.unavailableReason).toBe(unavailableReason)
        }
    })
})
