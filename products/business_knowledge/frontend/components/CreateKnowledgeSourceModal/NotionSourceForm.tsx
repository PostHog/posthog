import { Form } from 'kea-forms'

import { LemonSelect, Link } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'
import { LemonInput } from 'lib/lemon-ui/LemonInput'

import type { RefreshIntervalOption } from '../../api'
import { businessKnowledgeLogic } from '../../scenes/sources/businessKnowledgeLogic'
import { NOTION_MAX_PAGES } from '../../sourceFormUtils'
import { AlwaysIncludeField } from '../AlwaysIncludeField/AlwaysIncludeField'

export function NotionSourceForm({
    refreshIntervalOptions,
}: {
    refreshIntervalOptions: RefreshIntervalOption[]
}): JSX.Element {
    return (
        <Form logic={businessKnowledgeLogic} formKey="notionSource" className="flex flex-col gap-2">
            <LemonField name="name" label="Name">
                <LemonInput placeholder="e.g. Support wiki" />
            </LemonField>
            <LemonField name="notion_token" label="Integration token">
                <LemonInput
                    type="password"
                    autoComplete="off"
                    placeholder="Paste the token from Notion"
                    data-attr="business-knowledge-notion-token"
                />
            </LemonField>
            <p className="text-xs text-muted">
                In Notion, create an internal integration that can read content, then add it to the pages and databases
                you want indexed. PostHog reads only what you share with the integration.{' '}
                <Link to="https://www.notion.so/profile/integrations" target="_blank">
                    Open Notion integrations
                </Link>
            </p>
            <LemonField
                name="max_pages"
                label="Max pages"
                info="PostHog indexes the most recently edited pages first. Each database row counts as a page."
            >
                <LemonInput type="number" min={1} max={NOTION_MAX_PAGES} />
            </LemonField>
            <LemonField
                name="refresh_interval"
                label="Auto-refresh"
                info="How often PostHog reads Notion again for new, edited, and removed pages."
            >
                <LemonSelect options={refreshIntervalOptions} />
            </LemonField>
            <AlwaysIncludeField />
        </Form>
    )
}
