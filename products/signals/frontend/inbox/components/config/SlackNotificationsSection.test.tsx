import '@testing-library/jest-dom'

import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import type { IntegrationType } from '~/types'

import { SlackNotificationsSection } from './SlackNotificationsSection'

const WORKSPACE = {
    id: 1,
    kind: 'slack',
    display_name: 'PostHog',
    // A real install records what Slack granted, and the direct message needs users:read.
    config: { scope: 'chat:write,channels:read,users:read' },
} as IntegrationType
const DM_TARGET = 'U0123ABC456|@sam'
const DM_SAVED = 'PostHog sends these to @sam in Slack.'
// Anchored: the team card's copy carries the same sentence, after one of its own.
const CHANNEL_HELP = /^PostHog must be in the channel/

describe('SlackNotificationsSection', () => {
    let workspace: IntegrationType = WORKSPACE
    let teamConfig: Record<string, unknown> = { default_slack_notification_channel: null }
    let autonomyConfig: Record<string, unknown> | null = null
    let saves: Record<string, unknown>[] = []
    let saveGate: Promise<void> | null = null

    beforeEach(() => {
        initKeaTests()
        workspace = WORKSPACE
        teamConfig = { default_slack_notification_channel: null }
        autonomyConfig = null
        saves = []
        saveGate = null
        // msw handlers reset between tests, so register per test rather than once per file.
        useMocks({
            get: {
                '/api/projects/:team_id/integrations/': () => [200, { results: [workspace] }],
                '/api/environments/:team_id/integrations/:id/channels': () => [200, { channels: [], has_more: false }],
                '/api/projects/:team_id/signals/config/': () => [200, teamConfig],
                '/api/users/@me/signal_autonomy/': () =>
                    autonomyConfig ? [200, autonomyConfig] : [404, { detail: 'Not found' }],
            },
            post: {
                '/api/users/@me/signal_autonomy/': async ({ request }) => {
                    const body = (await request.clone().json()) as Record<string, unknown>
                    saves.push(body)
                    await saveGate
                    // The client never names the direct message target; the API answers with it.
                    const { slack_notification_direct_message: wantsDm, ...fields } = body
                    autonomyConfig = {
                        ...autonomyConfig,
                        ...fields,
                        ...(wantsDm ? { slack_notification_channel: DM_TARGET } : {}),
                    }
                    return [200, autonomyConfig]
                },
            },
        })
    })
    afterEach(cleanup)

    it('opens a saved direct message on the direct message tab', async () => {
        autonomyConfig = { slack_notification_integration_id: 1, slack_notification_channel: DM_TARGET }

        render(<SlackNotificationsSection />)

        expect(await screen.findByText(DM_SAVED)).toBeInTheDocument()
        expect(screen.queryByText(CHANNEL_HELP)).not.toBeInTheDocument()
    })

    // The channel picker emits a clear when it mounts empty, which must not wipe a saved target.
    it('keeps a saved direct message when the channel tab is opened', async () => {
        autonomyConfig = { slack_notification_integration_id: 1, slack_notification_channel: DM_TARGET }

        render(<SlackNotificationsSection />)
        expect(await screen.findByText(DM_SAVED)).toBeInTheDocument()
        await userEvent.click(screen.getByText('Channel'))

        expect(await screen.findByText(CHANNEL_HELP)).toBeInTheDocument()
        await new Promise((resolve) => setTimeout(resolve, 300))
        expect(saves).toEqual([])
    })

    it('turns the card on straight into a direct message', async () => {
        render(<SlackNotificationsSection />)

        await userEvent.click(await screen.findByLabelText('Enable Slack notifications'))

        expect(await screen.findByText(DM_SAVED)).toBeInTheDocument()
        expect(saves).toEqual([{ slack_notification_integration_id: 1, slack_notification_direct_message: true }])
    })

    // Switching from a channel asks the API for the target, since only it knows the member id.
    it('replaces a saved channel with a direct message', async () => {
        autonomyConfig = { slack_notification_integration_id: 1, slack_notification_channel: 'C0123ABC456|#alerts' }

        render(<SlackNotificationsSection />)
        await userEvent.click(await screen.findByText('Direct message'))
        await userEvent.click(await screen.findByText('Send me a direct message'))

        expect(await screen.findByText(DM_SAVED)).toBeInTheDocument()
        expect(saves).toEqual([{ slack_notification_integration_id: 1, slack_notification_direct_message: true }])
    })

    it('disables the switch while the direct message is being saved', async () => {
        let finishSave: () => void = () => {}
        saveGate = new Promise((resolve) => {
            finishSave = resolve
        })

        render(<SlackNotificationsSection />)
        const toggle = await screen.findByLabelText('Enable Slack notifications')
        await userEvent.click(toggle)

        expect(toggle).toBeDisabled()
        finishSave()
        expect(await screen.findByText(DM_SAVED)).toBeInTheDocument()
    })

    // A workspace that cannot resolve a member can never deliver a direct message, so the save
    // only ever came back as a red toast the user could not act on. An install that records no
    // scopes is the same case: assuming it has users:read is what produced that toast.
    it.each<[string, Record<string, unknown> | undefined]>([
        ['users:read was never granted', { scope: 'chat:write,channels:read' }],
        ['no scopes are recorded', undefined],
    ])('asks for a reconnect instead of saving a direct message when %s', async (_label, config) => {
        workspace = { ...WORKSPACE, config } as IntegrationType

        render(<SlackNotificationsSection />)
        await userEvent.click(await screen.findByLabelText('Enable Slack notifications'))

        expect(await screen.findByText(/Reconnect Slack to grant it/)).toBeInTheDocument()
        expect(saves).toEqual([])
    })

    it('returns to direct message mode after notifications are disabled', async () => {
        autonomyConfig = { slack_notification_integration_id: 1, slack_notification_channel: DM_TARGET }

        render(<SlackNotificationsSection />)
        await userEvent.click(await screen.findByText('Channel'))
        const toggle = screen.getByLabelText('Enable Slack notifications')
        await userEvent.click(toggle)
        await waitFor(() => expect(toggle).not.toBeDisabled())
        await userEvent.click(toggle)

        expect(await screen.findByText(DM_SAVED)).toBeInTheDocument()
    })

    it('shows automatic direct messages state and saves opt-out when toggled off', async () => {
        teamConfig = {
            default_slack_notification_channel: 'C0456DEF789|#posthog-inbox',
            slack_automatic_direct_messages: { enabled: true, matched: true },
        }

        render(<SlackNotificationsSection />)

        const toggle = await screen.findByLabelText('Automatic Slack direct messages')
        expect(toggle).toBeChecked()
        expect(
            screen.getByText(/PostHog automatically sends you a direct message for P0 to P2 reports assigned to you/)
        ).toBeInTheDocument()

        await userEvent.click(toggle)

        await waitFor(() => expect(saves).toEqual([{ slack_automatic_direct_messages: false }]))
        expect(
            await screen.findByText(/Automatic direct messages for P0 to P2 reports are turned off/)
        ).toBeInTheDocument()
    })

    it('shows unmatched notice when automatic direct messages could not match the user', async () => {
        teamConfig = {
            default_slack_notification_channel: 'C0456DEF789|#posthog-inbox',
            slack_automatic_direct_messages: { enabled: true, matched: false },
        }

        render(<SlackNotificationsSection />)

        expect(
            await screen.findByText(/PostHog could not match your email to a member in this Slack workspace/)
        ).toBeInTheDocument()
    })
})
