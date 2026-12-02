import { IconBell, IconDashboard, IconGraph, IconLetter, IconNotebook, IconPlug, IconRewindPlay } from '@posthog/icons'

import { IconMicrosoftTeams, IconSlack } from 'lib/lemon-ui/icons'

import type { MemberOffboardingResourceApi } from 'products/platform_features/frontend/generated/api.schemas'

export const DESTINATION_ICONS: Record<string, JSX.Element> = {
    email: <IconLetter />,
    slack: <IconSlack />,
    teams: <IconMicrosoftTeams />,
}

export const RESOURCE_ICONS: Record<MemberOffboardingResourceApi['kind'], JSX.Element> = {
    dashboard: <IconDashboard />,
    insight: <IconGraph />,
    notebook: <IconNotebook />,
    recording: <IconRewindPlay />,
    subscription: <IconBell />,
    alert: <IconBell />,
    mcp_shared_connection: <IconPlug />,
    mcp_agent_grant: <IconPlug />,
}
