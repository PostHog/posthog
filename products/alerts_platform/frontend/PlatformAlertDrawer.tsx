import { BindLogic, useActions, useValues } from 'kea'

import { LemonDrawer } from 'lib/lemon-ui/LemonDrawer/LemonDrawer'

import { PlatformAlertDrawerContent } from './PlatformAlertDrawerContent'
import { platformAlertLogic } from './platformAlertLogic'
import { platformAlertsLogic } from './platformAlertsLogic'

/** The alert a list row opened, shown beside the list. */
export function PlatformAlertDrawer(): JSX.Element {
    const { openedAlertId } = useValues(platformAlertsLogic)
    const { setOpenedAlertId } = useActions(platformAlertsLogic)

    return (
        <LemonDrawer
            isOpen={openedAlertId !== null}
            onClose={() => setOpenedAlertId(null)}
            simple
            aria-label="Alert details"
            hideCloseButton
            resizable
            // pinned: the saved drawer width lives under this key
            resizerLogicKey="platform-alert-drawer"
            // The list stays readable beside the drawer, so the backdrop dims it but does not blur it.
            overlayClassName="backdrop-blur-none!"
            data-attr="platform-alert-drawer"
        >
            {openedAlertId ? (
                <BindLogic logic={platformAlertLogic} props={{ id: openedAlertId }}>
                    <PlatformAlertDrawerContent
                        key={openedAlertId}
                        alertId={openedAlertId}
                        onClose={() => setOpenedAlertId(null)}
                    />
                </BindLogic>
            ) : null}
        </LemonDrawer>
    )
}
