import { FEATURE_FLAGS, type FeatureFlagKey } from 'lib/constants'
import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'

export interface WorkflowTemplate {
    title: string
    description: string
    // Events that start the workflow. The first one is shown on the card.
    triggers: string[]
    // Id of the global workflow template in products/workflows/backend/templates
    templateId: string
    // The flag that gates a step this template uses. The workflows API hides the template without it.
    featureFlag?: FeatureFlagKey
}

export interface WorkflowTemplateGroup {
    title: string
    templates: WorkflowTemplate[]
}

const ANY_TICKET_EVENT = [
    '$conversation_ticket_created',
    '$conversation_message_received',
    '$conversation_message_sent',
    '$conversation_ticket_status_changed',
]

// Lists every global workflow template tagged "support". supportWorkflowTemplates.test.ts fails when a template is missing here.
export const SUPPORT_WORKFLOW_TEMPLATE_GROUPS: WorkflowTemplateGroup[] = [
    {
        title: 'Ticket lifecycle',
        templates: [
            {
                title: 'New ticket → Slack or email',
                description:
                    'Post a message to a chosen Slack channel or email your support team whenever a customer opens a new ticket.',
                triggers: ['$conversation_ticket_created'],
                templateId: '019ce1f1-5d12-0000-e318-4b3ebd4b2aea',
            },
            {
                title: 'New ticket → AI triage and investigation',
                description:
                    'An AI agent investigates each new ticket, tags and prioritizes it, and saves its findings and a suggested reply as a private note.',
                triggers: ['$conversation_ticket_created'],
                templateId: '01a12fb6-3cfe-0000-5d45-25a5b3a944e0',
            },
            {
                title: 'New ticket → tag spam',
                description:
                    "An AI model reads each new ticket's first message and adds a 'spam' tag when it looks like spam, so you can filter those tickets out.",
                triggers: ['$conversation_ticket_created'],
                templateId: 'c00570d3-8f98-422f-89ea-430dcd2a499e',
                featureFlag: FEATURE_FLAGS.WORKFLOW_CLASSIFY_ACTION,
            },
            {
                title: 'New ticket → acknowledge',
                description:
                    'Reply on email and widget tickets to confirm you have them, so the customer can reply straight back.',
                triggers: ['$conversation_ticket_created'],
                templateId: '01a1352a-0c41-0000-6b1e-2f4e8a6d71c3',
            },
            {
                title: 'New ticket → session summary in Slack',
                description:
                    "Replay Vision summarizes the customer's session and posts it to Slack, so whoever picks up the ticket knows what happened.",
                triggers: ['$conversation_ticket_created'],
                templateId: 'f041bc74-fedd-4438-8455-ac97031b98a7',
            },
            {
                title: 'Team reply → email the customer',
                description:
                    'Email the customer when your team replies on a ticket that did not come in by email, so they see the answer.',
                triggers: ['$conversation_message_sent'],
                templateId: 'a638999a-bf53-4fde-af36-c85ad9827076',
            },
            {
                title: 'Customer reply → reopen ticket',
                description: 'Move pending, on hold and resolved tickets back to open when the customer replies.',
                triggers: ['$conversation_message_received'],
                templateId: '01a1352a-0c41-0000-1f8d-9b3a5c7e2d14',
            },
            {
                title: 'Pending → nudge, then auto-resolve',
                description:
                    'Nudge the customer after 5 days pending with no reply. Resolve the ticket 2 days later, then email a CSAT survey the next day.',
                triggers: ['$conversation_ticket_status_changed'],
                templateId: '01a1352a-0c41-0000-a4c2-6e1d0f8b3a57',
            },
        ],
    },
    {
        title: 'Routing',
        templates: [
            {
                title: 'New ticket → notify the account owner',
                description:
                    "Look up the customer's account in Customer analytics. If the account has a CSM, tag the ticket with their name and post to Slack.",
                triggers: ['$conversation_ticket_created'],
                templateId: '01a1352a-0c41-0000-0d3a-6f84e1b7c259',
            },
            {
                title: 'New ticket → prioritize important customers',
                description:
                    'Set tickets from important customers to high priority, assign them to your lead or on-call person, and post to Slack.',
                triggers: ['$conversation_ticket_created'],
                templateId: '01a1352a-0c41-0000-f15b-82c6d9a3e047',
            },
            {
                title: 'Customer reply → email the assignee',
                description: 'Email the person a ticket is assigned to when the customer replies on it.',
                triggers: ['$conversation_message_received'],
                templateId: '01a1352a-0c41-0000-6a92-c4e07b1f5d38',
            },
            {
                title: 'Customer reply → reassign when out of office',
                description:
                    'Reassign a ticket when the customer replies and the person it is assigned to is out of office.',
                triggers: ['$conversation_message_received'],
                templateId: '01a1352a-0c41-0000-b8e6-3c0f72d94a15',
            },
        ],
    },
    {
        title: 'SLAs',
        templates: [
            {
                title: 'New ticket → first response SLA',
                description:
                    "Set how soon your team should reply, based on the customer's plan, within your working hours.",
                triggers: ['$conversation_ticket_created'],
                templateId: '01a1352a-0c41-0000-5b93-e08a4c1f7d26',
            },
            {
                title: 'Team reply → follow-up SLA',
                description: 'Set a deadline for the next update when your team replies but leaves the ticket open.',
                triggers: ['$conversation_message_sent'],
                templateId: '01a1352a-0c41-0000-9f14-b6c03e7a2d58',
            },
            {
                title: 'Customer reply → next response SLA',
                description:
                    "Set how soon your team should reply next, based on the customer's plan. A sooner deadline already on the ticket is kept.",
                triggers: ['$conversation_message_received'],
                templateId: '01a1352a-0c41-0000-c7a0-1d5e93b8f4e2',
            },
            {
                title: 'Reopened → next response SLA',
                description:
                    'Set a new response deadline when someone on your team reopens a pending, on hold or resolved ticket.',
                triggers: ['$conversation_ticket_status_changed'],
                templateId: '01a1352a-0c41-0000-2e6f-8a4d1c9b5f73',
            },
            {
                title: 'Pending, on hold or resolved → pause SLA',
                description: 'Clear the SLA while you wait on the customer or the ticket is closed.',
                triggers: ['$conversation_ticket_status_changed'],
                templateId: '01a1352a-0c41-0000-4a8c-d27f15e6b093',
            },
            {
                title: 'SLA deadline in 1 hour → warn in Slack',
                description: "Post to Slack 1 hour before a ticket's SLA deadline if the ticket is still open.",
                triggers: ANY_TICKET_EVENT,
                templateId: '01a1352a-0c41-0000-e3b7-5f9a28c4d1e6',
            },
            {
                title: 'SLA overdue → escalate',
                description:
                    'Reassign tickets that are still open a day after their SLA deadline to a lead or team, and post to Slack.',
                triggers: ANY_TICKET_EVENT,
                templateId: '01a1352a-0c41-0000-7c25-a91e4b6f8d30',
            },
        ],
    },
    {
        title: 'CSAT',
        templates: [
            {
                title: 'Resolved → CSAT email',
                description: 'A day after a ticket is resolved, email the customer a one-click satisfaction survey.',
                triggers: ['$conversation_ticket_status_changed'],
                templateId: '01a1352a-0c41-0000-3d7e-c2b9f05a1e68',
            },
            {
                title: 'CSAT response → Slack and ticket note',
                description:
                    "Save the customer's CSAT answers as a private note on the ticket. Post to Slack when they leave a comment or a low score.",
                triggers: ['survey sent'],
                templateId: '01a1352a-0c41-0000-8e51-47f2d6b09c3a',
            },
        ],
    },
]

export function visibleSupportWorkflowTemplateGroups(featureFlags: FeatureFlagsSet): WorkflowTemplateGroup[] {
    return SUPPORT_WORKFLOW_TEMPLATE_GROUPS.map((group) => ({
        ...group,
        templates: group.templates.filter((template) => !template.featureFlag || !!featureFlags[template.featureFlag]),
    })).filter((group) => group.templates.length > 0)
}
