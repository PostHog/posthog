import { LinkedSlackThreadImport } from '../commentUtils'

// A discussion that started in Slack and was linked here. While its earlier replies are on their way, and
// when they couldn't be brought in, a note under the opening message says so.
export const linkedSlackThread = (importState: LinkedSlackThreadImport): Record<string, any> => ({
    next: null,
    previous: null,
    results: [
        {
            id: 'linked-0001',
            // The Slack author is also a PostHog member, so the discussion is credited to them.
            created_by: {
                id: 4,
                uuid: '018f1a2b-0000-0000-0000-000000000004',
                distinct_id: 'ada-distinct-id',
                first_name: 'Ada',
                last_name: '',
                email: 'ada.demo@posthog.com',
                is_email_verified: false,
                hedgehog_config: null,
                role_at_organization: 'engineering',
            },
            deleted: false,
            content: 'Has anyone seen exports stall like this?',
            rich_content: null,
            version: 0,
            created_at: '2025-10-08T09:10:36.000Z',
            item_id: '12345',
            item_context: { from_slack: true, slack_author_name: 'Ada', slack_import_state: importState },
            scope: 'Insight',
            source_comment: null,
            is_task: false,
            completed_at: null,
            completed_by: null,
            slack_thread: {
                channel_id: 'C0123ABCDEF',
                channel_name: 'team-exports',
                url: 'https://example.slack.com/archives/C0123ABCDEF/p1759914636000000',
                can_unlink: true,
                linked_at: '2025-10-09T14:00:00.000Z',
            },
        },
    ],
})
