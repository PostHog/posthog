import { MOCK_DEFAULT_ORGANIZATION } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'

import { useMocks } from '~/mocks/jest'
import { membersLogic } from '~/models/membersLogic'
import { initKeaTests } from '~/test/init'

import { inviteLogic } from './inviteLogic'

describe('inviteLogic', () => {
    let logic: ReturnType<typeof inviteLogic.build>

    beforeEach(async () => {
        initKeaTests(true, undefined, undefined, MOCK_DEFAULT_ORGANIZATION)
        logic = inviteLogic()
        logic.mount()
        logic.actions.ensureAllMembersLoaded()
        await expectLogic(membersLogic).toDispatchActions(['loadAllMembersSuccess'])
    })

    afterEach(() => {
        logic.unmount()
    })

    it.each([
        ['the current user', 'john.doe@posthog.com', true],
        ['another member, in any letter case', ' Rose.Dawson@PostHog.com', true],
        ['a new person', 'new.person@example.com', false],
    ])('marks an invite row for %s', async (_description, email, isExistingMember) => {
        logic.actions.updateInviteAtIndex({ target_email: email, isValid: true }, 0)

        await expectLogic(logic).toMatchValues({
            existingMemberInviteRows: [isExistingMember],
            canSubmit: !isExistingMember,
        })
    })

    it('keeps the rows and shows no success toast when a blocked invite is submitted', async () => {
        const successToast = jest.spyOn(lemonToast, 'success')
        logic.actions.updateInviteAtIndex({ target_email: 'rose.dawson@posthog.com', isValid: true }, 0)

        await expectLogic(logic, () => {
            logic.actions.inviteTeamMembers()
        })
            .toFinishAllListeners()
            .toMatchValues({
                invitesToSend: [expect.objectContaining({ target_email: 'rose.dawson@posthog.com' })],
            })
        expect(successToast).not.toHaveBeenCalled()
    })

    it.each([
        ['the entry point that opened the modal', 'dashboard_sharing' as const, 'dashboard_sharing'],
        ['no source when the modal opens without one', undefined, null],
    ])('sends %s with the bulk invite', async (_description, source, expectedSource) => {
        let sentSource: string | null | undefined
        useMocks({
            post: {
                '/api/organizations/:organization_id/invites/bulk/': ({ request }) => {
                    sentSource = new URL(request.url).searchParams.get('source')
                    return [201, [{ id: 'invite-id', target_email: 'new.person@example.com' }]]
                },
            },
        })
        logic.actions.showInviteModal(source)
        logic.actions.updateInviteAtIndex({ target_email: 'new.person@example.com', isValid: true }, 0)

        await expectLogic(logic, () => {
            logic.actions.inviteTeamMembers()
        }).toDispatchActions(['inviteTeamMembersSuccess'])
        expect(sentSource).toBe(expectedSource)
    })

    it('shows a message validation error under the field until the message changes', async () => {
        logic.actions.inviteTeamMembersFailure('', {
            status: 400,
            attr: 'message',
            code: 'invalid_url',
            detail: 'URLs are not allowed in this field.',
        })
        await expectLogic(logic).toMatchValues({ messageError: 'URLs are not allowed in this field.' })

        logic.actions.updateInviteAtIndex({ first_name: 'Jo' }, 0)
        await expectLogic(logic).toMatchValues({ messageError: 'URLs are not allowed in this field.' })

        logic.actions.updateMessage('no link this time')
        await expectLogic(logic).toMatchValues({ messageError: null })
    })
})
