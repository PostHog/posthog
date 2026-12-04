// PROTOTYPE (throwaway): the one create button. Every kind of message, plus a new sender.
import { IconBell, IconBolt, IconCode, IconMegaphone, IconPlus, IconServer } from '@posthog/icons'
import { LemonButton, LemonMenu } from '@posthog/lemon-ui'

import { LINKS } from '../prototypeData'

export function NewMenu(): JSX.Element {
    return (
        <LemonMenu
            items={[
                { label: 'Workflow', icon: <IconBolt />, to: LINKS.workflowNew },
                { label: 'Broadcast', icon: <IconMegaphone />, to: LINKS.broadcastNew },
                { label: 'Transactional email', icon: <IconCode />, to: LINKS.transactionalNew },
                { label: 'Push notification', icon: <IconBell />, to: LINKS.workflowNew },
                { label: 'Add sender', icon: <IconServer />, to: LINKS.senders },
            ]}
            placement="bottom-end"
        >
            <LemonButton type="primary" size="small" icon={<IconPlus />} data-attr="messaging-new">
                New
            </LemonButton>
        </LemonMenu>
    )
}
