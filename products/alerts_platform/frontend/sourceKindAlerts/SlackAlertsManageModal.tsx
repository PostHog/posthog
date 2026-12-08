import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { LemonModal, Link } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import { MAX_FAILURE_ALERTS, SlackAlertsRowLogicProps, slackAlertsRowLogic } from './slackAlertsRowLogic'
import { SourceKindAlertsTable } from './SourceKindAlertsTable'

export function SlackAlertsManageModal({
    logicProps,
    noun,
}: {
    logicProps: SlackAlertsRowLogicProps
    noun: string
}): JSX.Element {
    const logic = slackAlertsRowLogic(logicProps)
    const { manageOpen, atAlertLimit } = useValues(logic)
    const { closeManage, newAlertClicked } = useActions(logic)

    return (
        <LemonModal isOpen={manageOpen} onClose={closeManage} title="Slack alerts" width={960}>
            <div className="flex flex-col gap-4">
                {manageOpen ? (
                    <SourceKindAlertsTable
                        logicProps={logicProps}
                        noun={noun}
                        onOpen={(alert) => router.actions.push(urls.platformAlert(alert.id))}
                        onNew={newAlertClicked}
                        newAlertDisabledReason={
                            atAlertLimit ? `A project can have ${MAX_FAILURE_ALERTS} failure alerts.` : undefined
                        }
                    />
                ) : null}
                <p className="text-secondary text-sm m-0">
                    Email and in-app notices continue. Manage them in{' '}
                    <Link to={urls.settings('user-notifications')}>notification settings</Link>.
                </p>
            </div>
        </LemonModal>
    )
}
