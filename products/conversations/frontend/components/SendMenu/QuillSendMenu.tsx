import { IconSend } from '@posthog/icons'
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuShortcut,
    DropdownMenuTrigger,
    Text,
    ToolbarButton,
} from '@posthog/quill'

import { getReplyDestination } from '../Channels/ChannelsTag'
import { ReplyIcon } from '../ReplyIcon/ReplyIcon'
import { SEND_MENU_DIGITS, type SendMenuProps, useSendMenuShortcuts } from './useSendMenuShortcuts'

export function QuillSendMenu({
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

    return (
        <DropdownMenu open={visible} onOpenChange={onVisibilityChange}>
            <DropdownMenuTrigger
                render={
                    <ToolbarButton
                        variant="primary"
                        loading={loading}
                        disabledReason={disabledReason}
                        data-attr="send-menu-trigger"
                    />
                }
            >
                {children}
            </DropdownMenuTrigger>
            <DropdownMenuContent side="top" align="end" className="SendMenu min-w-80">
                <div className="flex flex-col gap-0.5 px-2 pt-1 pb-2" data-attr="send-menu">
                    <Text size="xs" variant="muted" render={<div />} className="flex items-center gap-1">
                        <ReplyIcon isPrivate={isPrivate} channel={channel} />
                        <span>{isPrivate ? 'Private note' : getReplyDestination(channel)}</span>
                    </Text>
                    <Text size="xs" weight="semibold" render={<div />} className="ph-no-capture">
                        {isPrivate ? 'Only your team will see this.' : audience}
                    </Text>
                    {statusLabel ? (
                        <Text size="xs" variant="muted" render={<div />}>{`Ticket status is ${statusLabel}.`}</Text>
                    ) : null}
                </div>
                <DropdownMenuSeparator />
                <DropdownMenuGroup>
                    <DropdownMenuItem onClick={() => onSend()}>
                        <IconSend />
                        {verb}
                        <DropdownMenuShortcut>Enter</DropdownMenuShortcut>
                    </DropdownMenuItem>
                    {choices.map((option, i) => (
                        <DropdownMenuItem key={option.value} onClick={() => onSend(option.value)}>
                            <IconSend />
                            {`${verb} and set ${option.statusLabel}`}
                            <DropdownMenuShortcut>{SEND_MENU_DIGITS[i]}</DropdownMenuShortcut>
                        </DropdownMenuItem>
                    ))}
                </DropdownMenuGroup>
                <DropdownMenuSeparator />
                <DropdownMenuItem onClick={onCancel}>
                    Cancel
                    <DropdownMenuShortcut>Esc</DropdownMenuShortcut>
                </DropdownMenuItem>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
