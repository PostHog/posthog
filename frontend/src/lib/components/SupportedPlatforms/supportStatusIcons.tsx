import { IconCheck, IconInfo, IconX } from '@posthog/icons'

import { SupportStatus } from './types'

export const SUPPORT_STATUS_ICONS: Record<SupportStatus, JSX.Element> = {
    supported: <IconCheck />,
    caveat: <IconInfo />,
    unsupported: <IconX />,
}
