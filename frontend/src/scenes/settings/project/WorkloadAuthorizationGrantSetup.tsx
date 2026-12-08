import posthog from 'posthog-js'

import { Link } from '@posthog/lemon-ui'
import { Button, Text } from '@posthog/quill'

import { CodeSnippet, Language } from 'lib/components/CodeSnippet'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { WorkloadProviderApi } from '~/generated/core/api.schemas'

export function WorkloadAuthorizationGrantSetup({ provider }: { provider: WorkloadProviderApi }): JSX.Element {
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    const intro = `The vault your agent sessions use needs a credential with these values, created through the ${provider.name} API. Each session then gets a short-lived token for this project, with no key stored in the vault.`
    const note =
        "If you created the credential to get your issuer ID, check that its aud_tenant is this project. Use the same MCP server URL in the agent's mcp_servers."
    const snippet = (
        <CodeSnippet
            language={Language.Text}
            thing="credential request"
            onCopy={() =>
                posthog.capture('workload trust policy snippet copied', { provider: provider.name, part: 'credential' })
            }
        >
            {provider.setup_snippet}
        </CodeSnippet>
    )

    if (todayRailNav) {
        return (
            <div className="flex flex-col gap-2">
                <Text size="xs" render={<p className="m-0" />}>
                    {intro}
                </Text>
                {snippet}
                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                    {note}
                </Text>
                <div>
                    <Button
                        variant="link"
                        size="inline"
                        nativeButton={false}
                        render={<LinkPrimitive to={provider.docs_url} target="_blank" />}
                    >
                        Read the {provider.name} setup guide
                    </Button>
                </div>
            </div>
        )
    }

    return (
        <div className="deprecated-space-y-2">
            <p className="mb-0">{intro}</p>
            {snippet}
            <p className="mb-0 text-secondary">{note}</p>
            <Link to={provider.docs_url} target="_blank">
                Read the {provider.name} setup guide
            </Link>
        </div>
    )
}
