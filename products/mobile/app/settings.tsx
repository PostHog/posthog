import type { ReactElement } from 'react'

import { SettingsScreen } from '@/features/settings/SettingsScreen'
import { OverlayHost } from '@/ui/OverlayPortal'

export default function SettingsRoute(): ReactElement {
    return (
        <OverlayHost>
            <SettingsScreen />
        </OverlayHost>
    )
}
