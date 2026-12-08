import { useActions, useValues } from 'kea'

import { Button, Spinner, Text } from '@posthog/quill'

import api from 'lib/api'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { pluralize } from 'lib/utils/strings'
import { urls } from 'scenes/urls'

import { SlackAlertsManageModal } from './SlackAlertsManageModal'
import { SlackAlertsRowLogicProps, SlackAlertsRowState, slackAlertsRowLogic } from './slackAlertsRowLogic'
import { SlackAlertsSetUpDialog } from './SlackAlertsSetUpDialog'
import { dataAttrPrefix } from './sourceKindAlertsLogic'

const NOT_SENT = 'Failures are not sent to Slack'

function rowMessage(state: SlackAlertsRowState, destinationSummary: string, notSendingCount: number): string {
    switch (state) {
        case 'error':
            return 'Could not load Slack alerts'
        case 'not_sending':
            return `${pluralize(notSendingCount, 'alert', 'alerts')} ${notSendingCount === 1 ? 'is' : 'are'} not sending`
        case 'all':
            return `Failures go to ${destinationSummary}`
        case 'some':
            return `Some failures go to ${destinationSummary}`
        default:
            return NOT_SENT
    }
}

function RowAction({ onClick, attr, children }: { onClick: () => void; attr: string; children: string }): JSX.Element {
    return (
        <Button variant="link" size="inline" className="text-xs" onClick={onClick} data-attr={attr}>
            {children}
        </Button>
    )
}

function ConnectSlackAction({ logicProps }: { logicProps: SlackAlertsRowLogicProps }): JSX.Element {
    const logic = slackAlertsRowLogic(logicProps)
    const { waitingForSlack } = useValues(logic)
    const { connectSlackClicked } = useActions(logic)

    if (waitingForSlack) {
        return (
            <Text size="xs" className="flex items-center gap-1 text-secondary">
                <Spinner />
                Waiting for Slack to connect
            </Text>
        )
    }
    return (
        <Button
            variant="link"
            size="inline"
            className="text-xs"
            nativeButton={false}
            render={
                <LinkPrimitive
                    // nosemgrep: prefer-codegen-api-namespaced-integrations - the generated authorize URL takes no query params
                    to={api.integrations.authorizeUrl({ kind: 'slack', next: urls.settings('project-integrations') })}
                    target="_blank"
                    disableClientSideRouting
                />
            }
            onClick={connectSlackClicked}
            data-attr={`${dataAttrPrefix(logicProps.analyticsNoun)}-connect-slack`}
        >
            Connect Slack
        </Button>
    )
}

export function SlackAlertsRow({
    logicProps,
    noun,
}: {
    logicProps: SlackAlertsRowLogicProps
    noun: string
}): JSX.Element | null {
    const logic = slackAlertsRowLogic(logicProps)
    const { rowState, destinationSummary, notSendingCount } = useValues(logic)
    const { openSetUp, openManage, loadAlerts } = useActions(logic)
    const attr = dataAttrPrefix(logicProps.analyticsNoun)

    const describesDestinations = rowState === 'all' || rowState === 'some'
    if (rowState === 'hidden' || (describesDestinations && !destinationSummary)) {
        return null
    }

    const manage = (
        <RowAction onClick={openManage} attr={`${attr}-manage`}>
            Manage
        </RowAction>
    )
    const actions: Record<SlackAlertsRowState, JSX.Element[]> = {
        hidden: [],
        error: [
            <RowAction key="retry" onClick={loadAlerts} attr={`${attr}s-retry`}>
                Retry
            </RowAction>,
        ],
        not_sending: [manage],
        no_slack: [<ConnectSlackAction key="connect" logicProps={logicProps} />],
        not_set_up: [
            <RowAction key="set-up" onClick={openSetUp} attr={`${attr}-set-up`}>
                Set up
            </RowAction>,
        ],
        all: [manage],
        some: [
            manage,
            <RowAction key="send-all" onClick={openSetUp} attr={`${attr}-send-all`}>
                Send all failures to Slack
            </RowAction>,
        ],
    }

    return (
        <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1" data-attr={`${attr}-slack-row`}>
            <Text size="xs" className="text-secondary">
                {rowMessage(rowState, destinationSummary, notSendingCount)}
            </Text>
            {actions[rowState].map((action, index) => (
                <span key={index} className="flex items-baseline gap-2">
                    <Text size="xs" className="text-tertiary" aria-hidden>
                        ·
                    </Text>
                    {action}
                </span>
            ))}
            <SlackAlertsSetUpDialog logicProps={logicProps} />
            <SlackAlertsManageModal logicProps={logicProps} noun={noun} />
        </div>
    )
}
