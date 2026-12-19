import { useActions, useValues } from 'kea'
import { ReactNode } from 'react'

import { Callout, CalloutClose, CalloutContent, CalloutDescription, CalloutIcon } from '@posthog/quill'

import { lemonBannerLogic } from 'lib/lemon-ui/LemonBanner/lemonBannerLogic'

export function QuillPlayerWarning({
    dismissKey,
    children,
}: {
    dismissKey: string
    children: ReactNode
}): JSX.Element | null {
    const logic = lemonBannerLogic({ dismissKey })
    const { isDismissed } = useValues(logic)
    const { dismiss } = useActions(logic)

    if (isDismissed) {
        return null
    }

    return (
        <Callout data-quill tone="warning" className="shrink-0">
            <CalloutIcon />
            <CalloutContent>
                <CalloutDescription>{children}</CalloutDescription>
            </CalloutContent>
            <CalloutClose aria-label="Dismiss playback warning" onClick={dismiss} />
        </Callout>
    )
}
