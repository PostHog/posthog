// PROTOTYPE (throwaway): the sender card folded into one header pill. Click to expand.
import { IconCheckCircle, IconChevronDown } from '@posthog/icons'
import { LemonButton, LemonDropdown } from '@posthog/lemon-ui'

import { SENDER_HEALTH } from '../prototypeData'
import { SenderCard } from './SenderCard'

export function SenderPill(): JSX.Element {
    return (
        <LemonDropdown
            overlay={
                <div className="w-[26rem] p-2">
                    <SenderCard bordered={false} />
                </div>
            }
            placement="bottom-end"
            closeOnClickInside={false}
        >
            <LemonButton
                size="small"
                type="secondary"
                icon={<IconCheckCircle className="text-success" />}
                sideIcon={<IconChevronDown />}
                data-attr="messaging-sender-pill"
            >
                Senders · {SENDER_HEALTH.status} · {SENDER_HEALTH.bounceRate}% bounce
            </LemonButton>
        </LemonDropdown>
    )
}
