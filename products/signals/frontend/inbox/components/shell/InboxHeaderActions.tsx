import { useValues } from 'kea'

import { inboxSceneLogic } from '../../inboxSceneLogic'
import { ScoutsRosterActions } from '../config/scouts/ScoutsRosterActions'
import { InboxSettingsButton } from './InboxSettingsButton'
import { InboxTriageButton } from './InboxTriageButton'

/**
 * Each tab's primary action sits in the scene header rather than inside the tab: one predictable
 * place, and it stays reachable when filters narrow the tab down to nothing.
 */
export function InboxHeaderActions(): JSX.Element {
    const { activeTab, homePaneHidesTabs, scoutsInAutomate } = useValues(inboxSceneLogic)

    return (
        <>
            {activeTab === 'scouts' && <ScoutsRosterActions />}
            {activeTab === 'reports' &&
                (homePaneHidesTabs ? (
                    <InboxTriageButton />
                ) : (
                    <div className="hidden @2xl/inbox:contents">
                        <InboxTriageButton />
                    </div>
                ))}
            {/* The Scouts page of the Automate pane is not part of the inbox, so it gets no link to inbox settings. */}
            {!scoutsInAutomate && <InboxSettingsButton />}
        </>
    )
}
