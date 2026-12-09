import { render, within } from '@testing-library/react'

import { ActivityLogItem } from 'lib/components/ActivityLog/humanizeActivity'

import { ActivityScope } from '~/types'

import { organizationActivityDescriber } from './activityDescriptions'

describe('organizationActivityDescriber', () => {
    const makeInviteLogItem = (
        context: Record<string, any>,
        overrides: Partial<ActivityLogItem> = {}
    ): ActivityLogItem => ({
        user: { first_name: 'Grace', last_name: 'Hopper', email: 'grace@example.com' },
        activity: 'created',
        created_at: '2026-06-04T00:00:00Z',
        scope: ActivityScope.ORGANIZATION_INVITE,
        detail: {
            merge: null,
            trigger: null,
            changes: null,
            name: null,
            context: {
                organization_name: 'Analytics Inc',
                target_email: 'newcomer@example.com',
                level: 'member',
                inviter_user_name: 'Ada Lovelace',
                inviter_user_email: 'ada@example.com',
                ...context,
            },
        },
        ...overrides,
    })

    // Base UI marks the element it merges the tooltip trigger onto. Opening the popup is not
    // reliable in jsdom because of the hover delay, so assert on the trigger instead.
    const renderInviterName = (context: Record<string, any>, overrides?: Partial<ActivityLogItem>): HTMLElement => {
        const { description, summary } = organizationActivityDescriber(makeInviteLogItem(context, overrides))
        const actor = render(<>{summary?.actor}</>).container
        const inviter = within(actor).getByText('Ada Lovelace')
        expect(inviter.classList.contains('ph-no-capture')).toBe(true)
        const { container } = render(description as JSX.Element)
        expect(inviter.hasAttribute('data-base-ui-tooltip-trigger')).toBe(
            within(container).getByText('Ada Lovelace').hasAttribute('data-base-ui-tooltip-trigger')
        )
        return within(container).getByText('Ada Lovelace')
    }

    it.each([
        ['offers the inviter email on an ordinary invite row', {}, undefined, true],
        ['stays plain when the context carries no inviter email', { inviter_user_email: null }, undefined, false],
        [
            'stays plain when a staff member was impersonating the actor',
            {},
            { was_impersonated: true } as Partial<ActivityLogItem>,
            false,
        ],
        ['stays plain when the actor is the system', {}, { is_system: true } as Partial<ActivityLogItem>, false],
    ])('%s', (_name, context, overrides, expectTooltip) => {
        const element = renderInviterName(context, overrides)
        expect(element.hasAttribute('data-base-ui-tooltip-trigger')).toBe(expectTooltip)
        expect(element.classList.contains('ph-no-capture')).toBe(true)
    })

    it.each([
        ['service_account', 'Grace Hopper created service account Deploy in organization Analytics Inc'],
        ['human', 'Grace Hopper added user Deploy (user-1@service.example.com) to organization Analytics Inc'],
    ])('describes a new %s membership', (userType, expected) => {
        const { description } = organizationActivityDescriber({
            ...makeInviteLogItem({
                user_name: 'Deploy',
                user_email: 'user-1@service.example.com',
                user_type: userType,
            }),
            scope: ActivityScope.ORGANIZATION_MEMBERSHIP,
        })
        expect(render(description as JSX.Element).container.textContent).toBe(expected)
    })

    it.each([
        ['disabled', 'Grace Hopper disabled service account Deploy in organization Analytics Inc'],
        ['enabled', 'Grace Hopper enabled service account Deploy in organization Analytics Inc'],
    ])('describes a %s service account', (activity, expected) => {
        const { description } = organizationActivityDescriber({
            ...makeInviteLogItem({ user_name: 'Deploy', user_type: 'service_account' }),
            scope: ActivityScope.ORGANIZATION_MEMBERSHIP,
            activity,
        })
        expect(render(description as JSX.Element).container.textContent).toBe(expected)
    })

    it('describes a renamed service account with its previous name', () => {
        const logItem = makeInviteLogItem({ user_name: 'Deploy', user_type: 'service_account' })
        const { description, summary } = organizationActivityDescriber({
            ...logItem,
            scope: ActivityScope.ORGANIZATION_MEMBERSHIP,
            activity: 'renamed',
            detail: {
                ...logItem.detail,
                changes: [
                    {
                        type: ActivityScope.ORGANIZATION_MEMBERSHIP,
                        action: 'changed',
                        field: 'name',
                        before: 'CI',
                        after: 'Deploy',
                    },
                ],
            },
        })
        expect(render(description as JSX.Element).container.textContent).toBe(
            'Grace Hopper renamed service account CI to Deploy in organization Analytics Inc'
        )
        expect(render(<>{summary?.action}</>).container.textContent).toBe('Renamed a service account from CI to')
    })
})
