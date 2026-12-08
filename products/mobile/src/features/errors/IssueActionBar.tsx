import { Fragment, type ReactElement } from 'react'
import { ActivityIndicator, Text, View } from 'react-native'

import { useMobileLiquidGlass } from '@/lib/featureFlags'
import { FadeEdge } from '@/ui/FadeEdge'
import { GlassBackdrop, glassPressStyle } from '@/ui/GlassSurface'
import { CheckCircleIcon } from '@/ui/icons/CheckCircleIcon'
import { ComposeIcon } from '@/ui/icons/ComposeIcon'
import { EyeOffIcon } from '@/ui/icons/EyeOffIcon'
import { RefreshIcon } from '@/ui/icons/RefreshIcon'
import type { IconProps } from '@/ui/icons/types'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useTheme } from '@/ui/theme'
import { iconSizes, layout, radii, type } from '@/ui/tokens'
import { bottomOffset, useScreenInsets } from '@/ui/useScreenInsets'

interface IssueActionBarProps {
    active: boolean
    pending: boolean
    onResolve: () => void
    onSuppress: () => void
    onReopen: () => void
    onChat: () => void
}

interface PillButton {
    key: string
    label: string
    Icon: (props: IconProps) => ReactElement
    onPress: () => void
}

export function IssueActionBar({
    active,
    pending,
    onResolve,
    onSuppress,
    onReopen,
    onChat,
}: IssueActionBarProps): ReactElement {
    const { colors, shadows } = useTheme()
    const styles = useStyles()
    const insets = useScreenInsets()
    const glass = useMobileLiquidGlass()
    const buttons: PillButton[] = active
        ? [
              { key: 'resolve', label: 'Resolve', Icon: CheckCircleIcon, onPress: onResolve },
              { key: 'suppress', label: 'Suppress', Icon: EyeOffIcon, onPress: onSuppress },
          ]
        : [{ key: 'reopen', label: 'Reopen', Icon: RefreshIcon, onPress: onReopen }]
    return (
        <View
            style={[styles.bar, glass && styles.glassBar, { paddingBottom: bottomOffset(insets, 38) }]}
            testID="issue-action-bar"
        >
            {glass ? (
                <View pointerEvents="none" aria-hidden style={styles.fade}>
                    <FadeEdge direction="up" solid={0.35} curve="smooth" />
                </View>
            ) : null}
            <View style={[styles.pillFrame, glass ? styles.glassBorder : [styles.pill, shadows.actionPill]]}>
                {glass ? <GlassBackdrop radius={27} /> : null}
                <View style={styles.inner}>
                    {buttons.map(({ key, label, Icon, onPress }, index) => (
                        <Fragment key={key}>
                            {index > 0 ? <View style={styles.divider} /> : null}
                            <Pressable44
                                onPress={onPress}
                                disabled={pending}
                                accessibilityRole="button"
                                accessibilityLabel={label}
                                accessibilityState={{ disabled: pending, busy: pending }}
                                pressedBackground={glass ? colors.pressOverlay : colors.background}
                                style={styles.button}
                                testID={`issue-${key}`}
                            >
                                {pending ? (
                                    <ActivityIndicator size="small" color={colors.muted} />
                                ) : (
                                    <Icon size={iconSizes.control} />
                                )}
                                <Text style={[styles.label, pending && styles.labelPending]} numberOfLines={1}>
                                    {label}
                                </Text>
                            </Pressable44>
                        </Fragment>
                    ))}
                </View>
            </View>
            <Pressable44
                onPress={onChat}
                accessibilityRole="button"
                accessibilityLabel="Chat about this issue"
                pressedBackground={glass ? undefined : colors.inkHover}
                pressedStyle={glass ? glassPressStyle : undefined}
                style={[styles.chat, !glass && [styles.solidChat, shadows.fab]]}
                haptic="selection"
                testID="issue-chat"
            >
                {glass ? <GlassBackdrop radius={27} variant="accent" /> : null}
                <ComposeIcon size={iconSizes.navigation} color={glass ? colors.onAccent : colors.onInk} />
            </Pressable44>
        </View>
    )
}

const useStyles = createStyles(({ colors }) => ({
    bar: {
        flexDirection: 'row',
        alignItems: 'center',
        gap: 10,
        backgroundColor: colors.background,
        paddingTop: 10,
        paddingHorizontal: layout.actionBarGutter,
        borderTopWidth: 1,
        borderTopColor: colors.footerHairline,
    },
    // 52pt buttons inside a 1pt border, the same as the report's action pill.
    pillFrame: { flex: 1, height: 54, borderWidth: 1 },
    pill: {
        borderRadius: radii.pill,
        backgroundColor: colors.surface,
        borderColor: colors.hairline,
    },
    glassBorder: { borderColor: 'transparent' },
    glassBar: { borderTopColor: 'transparent' },
    fade: { position: 'absolute', top: -12, left: 0, right: 0, height: 12 },
    inner: {
        flex: 1,
        flexDirection: 'row',
        borderRadius: radii.pill,
        overflow: 'hidden',
    },
    button: {
        flex: 1,
        minWidth: 0,
        flexDirection: 'row',
        alignItems: 'center',
        justifyContent: 'center',
        gap: 6,
    },
    label: {
        ...type.bodySmallStrong,
        color: colors.ink,
    },
    labelPending: {
        color: colors.muted,
    },
    solidChat: { backgroundColor: colors.ink },
    divider: {
        width: 1,
        marginVertical: 14,
        backgroundColor: colors.hairline,
    },
    chat: {
        width: 54,
        height: 54,
        borderRadius: radii.pill,
        alignItems: 'center',
        justifyContent: 'center',
    },
}))
