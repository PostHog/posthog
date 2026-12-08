import { memo, type ReactElement } from 'react'
import { Text, View } from 'react-native'

import type { RowAnchor } from '@/features/inbox/contextMenuPlacement'
import { useMenuTrigger } from '@/features/views/list/useMenuTrigger'
import { formatRelativeAgo } from '@/lib/dates'
import type { ChatListItem, ChatOrigin } from '@/model/types'
import { Dot } from '@/ui/Dot'
import { GroupFrame, type GroupPosition, groupedRowLayout, groupedRowTextInset } from '@/ui/GroupedListRow'
import { IconTile } from '@/ui/IconTile'
import { ChatBubbleIcon } from '@/ui/icons/ChatBubbleIcon'
import { GitBranchIcon } from '@/ui/icons/GitBranchIcon'
import { MonoText } from '@/ui/MonoText'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useColors } from '@/ui/theme'
import { radii, type } from '@/ui/tokens'

import { sessionStatusDisplay } from './sessionStatus'

interface ChatRowProps {
    item: ChatListItem
    position: GroupPosition
    now: Date
    onOpen: (item: ChatListItem) => void
    onLongPress: (item: ChatListItem, anchor: RowAnchor) => void
}

const ORIGIN_LABEL: Record<ChatOrigin, string> = {
    chat: 'Chat',
    report: 'Report',
    session: 'Session',
}

export const ChatRow = memo(function ChatRow({ item, position, now, onOpen, onLongPress }: ChatRowProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    const menu = useMenuTrigger(item, onLongPress)
    const hasActions = item.kind !== 'conversation'
    const when = formatRelativeAgo(item.updatedAt, now)
    const status = sessionStatusDisplay(item.status, colors)
    const origin = ORIGIN_LABEL[item.origin]
    const metaText = `${origin}, ${status.label}, ${when}`
    return (
        <GroupFrame position={position} dividerInset={groupedRowTextInset}>
            <Pressable44
                ref={menu.ref}
                onPress={() => onOpen(item)}
                onLongPress={hasActions ? menu.onLongPress : undefined}
                accessibilityActions={hasActions ? menu.accessibilityActions : undefined}
                onAccessibilityAction={hasActions ? menu.onAccessibilityAction : undefined}
                pressedBackground={colors.sunken}
                style={styles.row}
                accessibilityLabel={`${item.title}, ${metaText}${item.pullRequestUrl ? ', has a pull request' : ''}`}
                testID={`chat-row-${item.id.replace(':', '-')}`}
            >
                <IconTile variant="grouped">
                    {item.origin === 'chat' ? <ChatBubbleIcon size={18} /> : <GitBranchIcon size={18} />}
                </IconTile>
                <View style={styles.body}>
                    <Text style={styles.title} numberOfLines={1}>
                        {item.title}
                    </Text>
                    <View style={styles.meta}>
                        <Text style={styles.metaText} numberOfLines={1}>
                            {origin}
                        </Text>
                        <View style={styles.separator} />
                        <Dot color={status.dotColor} />
                        <Text style={styles.metaText} numberOfLines={1}>
                            {status.label}
                        </Text>
                        <View style={styles.separator} />
                        <Text style={styles.metaText} numberOfLines={1}>
                            {when}
                        </Text>
                        {item.pullRequestUrl ? (
                            <View style={styles.chip}>
                                <MonoText size={11} color={colors.secondary}>
                                    PR
                                </MonoText>
                            </View>
                        ) : null}
                    </View>
                </View>
            </Pressable44>
        </GroupFrame>
    )
})

const useStyles = createStyles(({ colors }) => ({
    row: {
        flexDirection: 'row',
        alignItems: 'center',
        gap: groupedRowLayout.gap,
        paddingVertical: 12,
        paddingHorizontal: groupedRowLayout.padding,
    },
    body: {
        flex: 1,
        minWidth: 0,
        minHeight: 44,
        justifyContent: 'center',
    },
    title: {
        ...type.rowTitle,
        color: colors.ink,
    },
    meta: {
        marginTop: 3,
        flexDirection: 'row',
        alignItems: 'center',
        gap: 6,
    },
    metaText: {
        ...type.meta,
        color: colors.secondary,
        flexShrink: 1,
    },
    separator: {
        width: 3,
        height: 3,
        borderRadius: 1.5,
        backgroundColor: colors.dotSeparator,
    },
    chip: {
        paddingHorizontal: 6,
        borderRadius: radii.markSmall,
        backgroundColor: colors.sunken,
    },
}))
