import { type ComponentType, type ReactElement, useRef, useState } from 'react'
import { Text, View, type ViewInstance } from 'react-native'
import type { ReportAiAction } from '@/features/aiActions/model'
import type { RowAnchor } from '@/features/inbox/contextMenuPlacement'
import { MenuCard, MenuDivider } from '@/features/views/list/ViewsMenu'
import { GlassBackdrop, glassPressStyle } from '@/ui/GlassSurface'
import { ChatBubbleIcon } from '@/ui/icons/ChatBubbleIcon'
import { CheckCircleIcon } from '@/ui/icons/CheckCircleIcon'
import { ChevronUpDownIcon } from '@/ui/icons/ChevronUpDownIcon'
import { ComposeIcon } from '@/ui/icons/ComposeIcon'
import { ExternalLinkIcon } from '@/ui/icons/ExternalLinkIcon'
import { EyeOffIcon } from '@/ui/icons/EyeOffIcon'
import { ReassignIcon } from '@/ui/icons/ReassignIcon'
import { SparklesIcon } from '@/ui/icons/SparklesIcon'
import type { IconProps } from '@/ui/icons/types'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useTheme } from '@/ui/theme'
import { iconSizes, radii, type } from '@/ui/tokens'

import type { PullRequestLink } from './PullRequestCard'

interface FooterItem {
    label: string
    testID: string
    Icon: ComponentType<IconProps>
    onPress: () => void
}

interface Props {
    aiActions?: readonly ReportAiAction[]
    onAiAction?: (action: ReportAiAction) => void
    showHandoff: boolean
    glass: boolean
    awaitingDecision: boolean
    suggestResolve: boolean
    pullRequest?: PullRequestLink
    onTaskChat?: () => void
    onChat: () => void
    onReassign: () => void
    onResolve: () => void
    onDismiss: () => void
}

export function ReportFooterActions({
    aiActions = [],
    onAiAction,
    showHandoff,
    glass,
    awaitingDecision,
    suggestResolve,
    pullRequest,
    onTaskChat,
    onChat,
    onReassign,
    onResolve,
    onDismiss,
}: Props): ReactElement {
    const styles = useStyles()
    const { colors, shadows } = useTheme()
    const trigger = useRef<ViewInstance>(null)
    const [anchor, setAnchor] = useState<RowAnchor | null>(null)
    const aiItem = (action: ReportAiAction): FooterItem => ({
        label: action.label,
        testID: `ai-action-${action.key}`,
        Icon: SparklesIcon,
        onPress: () => onAiAction?.(action),
    })
    const available = onAiAction && !awaitingDecision ? aiActions : []
    const prActions = available.filter((action) => action.kind !== 'suggested_prompt').map(aiItem)
    const prompts = available.filter((action) => action.kind === 'suggested_prompt').map(aiItem)
    const link = pullRequest && {
        label: pullRequest.reviewRequired ? 'Review PR' : 'View PR',
        testID: 'review-pr',
        Icon: ExternalLinkIcon,
        onPress: pullRequest.open,
    }
    const resolve = { label: 'Resolve', testID: 'action-resolve', Icon: CheckCircleIcon, onPress: onResolve }
    const primary = awaitingDecision ? undefined : (prActions[0] ?? (suggestResolve ? resolve : link) ?? prompts[0])
    const reportItems: FooterItem[] = [
        ...(link ? [link] : []),
        ...(onTaskChat
            ? [{ label: 'View task activity', testID: 'view-task-activity', Icon: ChatBubbleIcon, onPress: onTaskChat }]
            : []),
        { label: 'Reassign', testID: 'action-reassign', Icon: ReassignIcon, onPress: onReassign },
        resolve,
        { label: 'Dismiss', testID: 'action-dismiss', Icon: EyeOffIcon, onPress: onDismiss },
    ]
    const groups = [
        { title: 'Pull request actions', items: prActions },
        { title: 'Suggested prompts', items: prompts },
        { title: 'Report actions', items: reportItems },
    ]
        .map((group) => ({ ...group, items: group.items.filter((item) => item !== primary) }))
        .filter((group) => group.items.length)
    const foreground = showHandoff ? colors.ink : colors.onAccent
    const primaryLabel = primary === resolve ? 'Resolve report' : primary?.label
    return (
        <View style={styles.row}>
            {primary ? (
                <Pressable44
                    onPress={primary.onPress}
                    haptic="selection"
                    accessibilityLabel={primaryLabel}
                    testID={primary.testID}
                    pressedBackground={glass ? undefined : showHandoff ? colors.pressed : colors.accentHover}
                    pressedStyle={glass ? glassPressStyle : undefined}
                    style={[styles.primary, glass ? styles.glassPrimary : showHandoff ? styles.neutral : styles.accent]}
                >
                    {glass ? <GlassBackdrop radius={27} variant={showHandoff ? 'regular' : 'accent'} /> : null}
                    <primary.Icon size={iconSizes.control} color={foreground} />
                    <Text style={[styles.primaryLabel, glass && styles.glassPrimaryLabel, { color: foreground }]}>
                        {primaryLabel}
                    </Text>
                </Pressable44>
            ) : null}
            <Pressable44
                ref={trigger}
                aria-haspopup="dialog"
                accessibilityLabel="Report actions"
                accessibilityState={{ expanded: !!anchor }}
                haptic="selection"
                onPress={() =>
                    trigger.current?.measureInWindow((x, y, width, height) => setAnchor({ x, y, width, height }))
                }
                style={[styles.more, !glass && styles.solidMore, !primary && styles.expandedMore]}
                pressedBackground={glass ? undefined : colors.pressed}
                pressedStyle={glass ? glassPressStyle : undefined}
                testID="report-actions-menu-button"
            >
                {glass ? <GlassBackdrop radius={27} /> : null}
                {!primary ? <Text style={styles.label}>Report actions</Text> : null}
                <ChevronUpDownIcon size={iconSizes.small} color={colors.tertiary} />
            </Pressable44>
            <Pressable44
                accessibilityLabel="Chat"
                onPress={onChat}
                pressedBackground={glass ? undefined : colors.inkHover}
                pressedStyle={glass ? glassPressStyle : undefined}
                style={[styles.chat, !glass && [styles.solidChat, shadows.fab]]}
                haptic="selection"
                testID="action-chat"
            >
                {glass ? <GlassBackdrop radius={27} /> : null}
                <ComposeIcon size={iconSizes.navigation} color={glass ? colors.ink : colors.onInk} />
            </Pressable44>
            {anchor ? (
                <MenuCard
                    visible
                    anchor={anchor}
                    onClose={() => setAnchor(null)}
                    accessibilityLabel="Report actions"
                    testID="report-actions-menu"
                >
                    {groups.map(({ title, items }, index) => (
                        <View key={title}>
                            {index > 0 ? <MenuDivider /> : null}
                            <Text style={styles.heading} accessibilityRole="header">
                                {title}
                            </Text>
                            {items.map(({ label, Icon, onPress, testID }) => (
                                <Pressable44
                                    key={testID}
                                    accessibilityLabel={label}
                                    testID={testID}
                                    pressedBackground={colors.pressed}
                                    style={styles.item}
                                    onPress={() => {
                                        setAnchor(null)
                                        onPress()
                                    }}
                                >
                                    <Icon size={iconSizes.control} color={colors.ink} />
                                    <Text style={styles.label}>{label}</Text>
                                </Pressable44>
                            ))}
                        </View>
                    ))}
                </MenuCard>
            ) : null}
        </View>
    )
}

const useStyles = createStyles(({ colors }) => ({
    row: { flexDirection: 'row', alignItems: 'center', gap: 8 },
    primary: {
        flex: 1,
        minWidth: 0,
        minHeight: 54,
        paddingHorizontal: 12,
        paddingVertical: 8,
        borderRadius: radii.pill,
        flexDirection: 'row',
        alignItems: 'center',
        justifyContent: 'center',
        gap: 7,
    },
    glassPrimary: { paddingHorizontal: 8, gap: 5 },
    glassPrimaryLabel: { fontSize: 15 },
    primaryLabel: { ...type.button, textAlign: 'center', flexShrink: 1 },
    neutral: { backgroundColor: colors.surface, borderWidth: 1, borderColor: colors.border },
    accent: { backgroundColor: colors.accent },
    more: {
        height: 54,
        width: 54,
        borderRadius: radii.pill,
        alignItems: 'center',
        justifyContent: 'center',
    },
    solidMore: { borderWidth: 1, borderColor: colors.border, backgroundColor: colors.surface },
    expandedMore: { flex: 1, flexDirection: 'row', gap: 8 },
    chat: {
        height: 54,
        width: 54,
        borderRadius: radii.pill,
        alignItems: 'center',
        justifyContent: 'center',
    },
    solidChat: { backgroundColor: colors.ink },
    item: {
        minHeight: 44,
        flexDirection: 'row',
        alignItems: 'center',
        gap: 10,
        paddingHorizontal: 10,
        paddingVertical: 7,
        borderRadius: radii.card,
    },
    heading: { ...type.meta, color: colors.secondary, fontWeight: '600', paddingHorizontal: 10, paddingTop: 6 },
    label: { ...type.bodySmall, color: colors.ink, flexShrink: 1 },
}))
