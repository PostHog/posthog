import { IconShield, IconShieldEmpty, IconShieldExclamation } from '@posthog/icons'
import { Badge, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import type { IdentityBadgeProps } from './IdentityBadge'
import { UNKNOWN_TEXT, UNVERIFIED_TEXT, VERIFIED_TEXT } from './identityBadgeCopy'

export function QuillIdentityBadge({ verified, iconOnly = false }: IdentityBadgeProps): JSX.Element {
    const tooltip = verified ? VERIFIED_TEXT : verified === false ? UNVERIFIED_TEXT : UNKNOWN_TEXT
    const icon = verified ? <IconShield /> : verified === false ? <IconShieldExclamation /> : <IconShieldEmpty />
    const label = verified ? 'Verified' : verified === false ? 'Unverified' : 'Unknown'

    return (
        <Tooltip>
            <TooltipTrigger
                render={
                    iconOnly ? (
                        <span
                            className={
                                verified
                                    ? 'text-success-foreground'
                                    : verified === false
                                      ? 'text-warning-foreground'
                                      : 'text-muted-foreground'
                            }
                            aria-label={`${label} identity`}
                            role="img"
                        />
                    ) : (
                        <Badge variant={verified ? 'success' : verified === false ? 'warning' : 'default'} />
                    )
                }
            >
                {icon}
                {iconOnly ? null : label}
            </TooltipTrigger>
            <TooltipContent className="max-w-80">{tooltip}</TooltipContent>
        </Tooltip>
    )
}
