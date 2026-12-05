import './hogKnowledge.scss'

import { IconDeskHog, IconLogomark, IconPlug } from '@posthog/icons'

import { DARK_MODE_INVERT_ICON_KINDS, ICONS } from 'lib/integrations/utils'

import type { IntegrationKind } from '~/types'

export function HogSourceIcon({ connection }: { connection: string }): JSX.Element {
    const kind = connection as IntegrationKind
    const icon = Object.hasOwn(ICONS, connection) ? ICONS[kind] : undefined
    return (
        <span className="HogsSourceIcon" aria-hidden>
            {connection === 'posthog' ? (
                <IconLogomark />
            ) : connection === 'topic' ? (
                <IconDeskHog />
            ) : icon ? (
                <img src={icon} alt="" className={DARK_MODE_INVERT_ICON_KINDS.has(kind) ? 'dark:invert' : undefined} />
            ) : (
                <IconPlug />
            )}
        </span>
    )
}
