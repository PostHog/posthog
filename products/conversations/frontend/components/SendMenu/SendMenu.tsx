import { IconSend } from '@posthog/icons'
import { LemonButton, LemonMenu, LemonMenuItem, Link } from '@posthog/lemon-ui'

import { getReplyDestination } from '../Channels/ChannelsTag'
import { ReplyIcon } from '../ReplyIcon/ReplyIcon'
import { SEND_MENU_DIGITS, type SendMenuProps, useSendMenuShortcuts } from './useSendMenuShortcuts'

export function SendMenu({
    visible,
    onVisibilityChange,
    onSend,
    onCancel,
    composerRef,
    verb,
    isPrivate,
    channel,
    audience,
    statusLabel,
    statusOptions,
    disabledReason,
    loading,
    children,
}: SendMenuProps & { children: React.ReactNode }): JSX.Element {
    const choices = useSendMenuShortcuts({ visible, statusOptions, onSend, onCancel, composerRef })

    const items: LemonMenuItem[] = [
        {
            label: verb,
            icon: <IconSend />,
            keyboardShortcut: ['enter'],
            onClick: () => onSend(),
        },
        ...choices.map(
            (option, i): LemonMenuItem => ({
                label: `${verb} and set ${option.statusLabel}`,
                keyboardShortcut: [SEND_MENU_DIGITS[i]],
                onClick: () => onSend(option.value),
            })
        ),
    ]

    return (
        <LemonMenu
            className="SendMenu"
            visible={visible}
            onVisibilityChange={onVisibilityChange}
            closeOnClickInside={false}
            placement="top-end"
            items={[
                {
                    title: (
                        <div className="min-w-80 px-2 pt-1 pb-2 border-b" data-attr="send-menu">
                            <div className="flex items-center gap-1 text-xs text-secondary">
                                <ReplyIcon isPrivate={isPrivate} channel={channel} />
                                <span>{isPrivate ? 'Private note' : getReplyDestination(channel)}</span>
                            </div>
                            <div className="ph-no-capture font-semibold">
                                {isPrivate ? 'Only your team will see this.' : audience}
                            </div>
                            {statusLabel ? (
                                <div className="text-xs text-secondary">{`Ticket status is ${statusLabel}.`}</div>
                            ) : null}
                        </div>
                    ),
                    items,
                    footer: (
                        <div className="flex items-center justify-between gap-4 px-2 pt-1 border-t text-xs text-secondary">
                            <span>Esc to go back and keep editing</span>
                            <Link onClick={onCancel}>Cancel</Link>
                        </div>
                    ),
                },
            ]}
        >
            <LemonButton type="primary" loading={loading} disabledReason={disabledReason} data-attr="send-menu-trigger">
                {children}
            </LemonButton>
        </LemonMenu>
    )
}
