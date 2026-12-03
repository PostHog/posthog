import './hogResources.scss'

import { IconDeskHog, IconLogomark, IconPlug } from '@posthog/icons'

import { ICONS } from 'lib/integrations/utils'

import type { IntegrationKind } from '~/types'

export function HogSourceIcon({ connection }: { connection: string }): JSX.Element {
    const icon = Object.hasOwn(ICONS, connection) ? ICONS[connection as IntegrationKind] : undefined
    return (
        <span className="HogsSourceIcon" aria-hidden>
            {connection === 'posthog' ? (
                <IconLogomark />
            ) : connection === 'topic' ? (
                <IconDeskHog />
            ) : icon ? (
                <img src={icon} alt="" />
            ) : (
                <IconPlug />
            )}
        </span>
    )
}
