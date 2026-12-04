// PROTOTYPE (throwaway): the one create button. Every kind of message, plus a new channel.
import { IconBolt, IconDecisionTree, IconMegaphone, IconPhone, IconPlus, IconServer } from '@posthog/icons'
import { LemonButton, LemonMenu } from '@posthog/lemon-ui'

import { LINKS } from '../prototypeData'

export function NewMenu(): JSX.Element {
    return (
        <LemonMenu
            items={[
                { label: 'Workflow', icon: <IconDecisionTree />, to: LINKS.workflowNew },
                { label: 'Broadcast', icon: <IconMegaphone />, to: LINKS.broadcastNew },
                { label: 'Transactional email', icon: <IconBolt />, to: LINKS.transactionalNew },
                { label: 'Push notification', icon: <IconPhone />, to: LINKS.workflowNew },
                { label: 'Add channel', icon: <IconServer />, to: LINKS.channels },
            ]}
            placement="bottom-end"
        >
            <LemonButton type="primary" size="small" icon={<IconPlus />} data-attr="messaging-new">
                New
            </LemonButton>
        </LemonMenu>
    )
}
