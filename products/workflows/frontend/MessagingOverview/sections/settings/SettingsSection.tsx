import { useActions } from 'kea'

import { LemonBanner, LemonButton } from '@posthog/lemon-ui'

import { Settings } from 'scenes/settings/Settings'

import { TransactionalWebhooks } from '../../../Transactional/webhooks/TransactionalWebhooks'
import { messagingOverviewLogic } from '../../messagingOverviewLogic'

export function SettingsSection(): JSX.Element {
    const { setSection } = useActions(messagingOverviewLogic)

    return (
        <div className="flex flex-col gap-6" data-attr="messaging-hub-settings">
            <LemonBanner type="info">
                <div className="flex flex-wrap items-center gap-2">
                    <span className="flex-1">Topics and the suppression list now live under Audience.</span>
                    <LemonButton
                        size="small"
                        type="secondary"
                        onClick={() => setSection('audience', 'topics')}
                        data-attr="messaging-hub-settings-topics"
                    >
                        Topics
                    </LemonButton>
                    <LemonButton
                        size="small"
                        type="secondary"
                        onClick={() => setSection('audience', 'suppression')}
                        data-attr="messaging-hub-settings-suppression"
                    >
                        Suppression list
                    </LemonButton>
                </div>
            </LemonBanner>
            <Settings
                logicKey="workflowsMessagingSettings"
                sectionId="environment-workflows"
                handleLocally
                hideSections
            />
            <section className="flex flex-col gap-2">
                <h2 className="m-0 text-lg font-semibold">Delivery webhooks</h2>
                <TransactionalWebhooks />
            </section>
        </div>
    )
}
