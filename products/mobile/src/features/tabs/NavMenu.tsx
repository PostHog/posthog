import { type ComponentType, type ReactElement, type ReactNode, useEffect, useState } from 'react'
import { ScrollView, type StyleProp, StyleSheet, Text, View, type ViewStyle } from 'react-native'
import { useAuthStore } from '@/auth/authStore'
import { ProjectSheet } from '@/features/projects/ProjectSheet'
import { InternalUsersToggle } from '@/features/settings/InternalUsersToggle'
import type { PostHogStatus } from '@/features/status/usePostHogStatus'
import { track } from '@/lib/analytics'
import { FloatingCard } from '@/ui/FloatingCard'
import { GlassSurface } from '@/ui/GlassSurface'
import { ChevronUpDownIcon } from '@/ui/icons/ChevronUpDownIcon'
import { ExternalLinkIcon } from '@/ui/icons/ExternalLinkIcon'
import { GlobeIcon } from '@/ui/icons/GlobeIcon'
import { GripIcon } from '@/ui/icons/GripIcon'
import { PinIcon } from '@/ui/icons/PinIcon'
import { SettingsIcon } from '@/ui/icons/SettingsIcon'
import { SignOutIcon } from '@/ui/icons/SignOutIcon'
import type { IconProps } from '@/ui/icons/types'
import { Pressable44 } from '@/ui/Pressable44'
import { useScreenBlurTarget } from '@/ui/ScreenBlur'
import { createStyles, useColors } from '@/ui/theme'
import { iconSizes, radii, type } from '@/ui/tokens'
import { useFloatingMenuStyle } from '@/ui/useFloatingMenuStyle'
import { useSceneDimensions } from '@/ui/useSceneDimensions'
import { topOffset, useScreenInsets } from '@/ui/useScreenInsets'

import { SignOutConfirm } from '../settings/SignOutConfirm'
import { TABS_MENU_TOP } from './TabsHeader'
import type { TabHeaderSlot } from './tabHeaderStore'

interface NavMenuProps {
    visible: boolean
    glass?: boolean
    projectName: string
    organizationName: string
    /** The focused tab's Edit pins row, in its own section above Settings. Null leaves the section out. */
    editPins: TabHeaderSlot['editPins']
    /** A list tab's rows, at the top while its tab is focused. Null leaves the section out. */
    navList: {
        /** Null while the navigation pin slot is retired. */
        pin: { pinned: boolean; onToggle: () => void } | null
        onOpenWeb: (() => void) | null
        showInternalUsersToggle: boolean
    } | null
    onClose: () => void
    status: PostHogStatus
    onOpenStatus: () => void
    onSettings: () => void
    onSignOut: () => void
    /** Replaces the rows with the sign-out confirmation. */
    confirmingSignOut: boolean
    signOutPending: boolean
    signOutError: string | null
    onCancelSignOut: () => void
    onConfirmSignOut: () => void
}

interface MenuRowProps {
    label: string
    Icon: ComponentType<IconProps>
    disabled?: boolean
    onPress: () => void
    look: MenuLook
    testID: string
}

interface MenuLook {
    pressed: string
    width: number
    top: number
    card: StyleProp<ViewStyle>
    initialScale?: number
    scrimColor?: string
    surface?: ReactNode
    header: StyleProp<ViewStyle>
    row: StyleProp<ViewStyle>
    divider: StyleProp<ViewStyle>
    sectionDivider: StyleProp<ViewStyle>
    confirm: StyleProp<ViewStyle>
}

function useMenuLook(glass: boolean): MenuLook {
    const colors = useColors()
    const styles = useStyles()
    const blurTarget = useScreenBlurTarget()
    const { width: windowWidth } = useSceneDimensions()
    if (!glass) {
        return {
            pressed: colors.sunken,
            width: Math.min(400, Math.round(windowWidth * 0.75) + 22),
            top: 60,
            card: styles.card,
            header: styles.header,
            row: styles.row,
            divider: styles.divider,
            sectionDivider: [styles.divider, styles.sectionDivider],
            confirm: styles.confirm,
        }
    }
    // The glass menu grows out of the header capsule and leaves the screen undimmed, like a system menu.
    return {
        pressed: colors.pressOverlay,
        width: Math.min(320, Math.max(254, Math.round(windowWidth * 0.65))),
        top: TABS_MENU_TOP,
        card: [styles.card, styles.glassCard],
        initialScale: 0.45,
        scrimColor: 'transparent',
        surface: (
            <View pointerEvents="none" style={StyleSheet.absoluteFill}>
                <GlassSurface variant="thick" radius={28} style={StyleSheet.absoluteFill} blurTarget={blurTarget} />
            </View>
        ),
        header: [styles.header, styles.glassRow],
        row: [styles.row, styles.glassRow],
        divider: [styles.divider, styles.glassDivider],
        sectionDivider: [styles.divider, styles.sectionDivider, styles.glassDivider],
        confirm: [styles.confirm, styles.glassConfirm],
    }
}

function MenuRow({ label, Icon, disabled = false, onPress, look, testID }: MenuRowProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    return (
        <Pressable44
            onPress={onPress}
            disabled={disabled}
            accessibilityLabel={label}
            accessibilityState={{ disabled }}
            pressedBackground={look.pressed}
            style={look.row}
            testID={testID}
        >
            <Icon size={iconSizes.control} color={disabled ? colors.disabled : undefined} />
            <Text style={[styles.rowLabel, disabled && styles.rowLabelDisabled]}>{label}</Text>
        </Pressable44>
    )
}

interface StatusRowProps {
    look: MenuLook
    statusUpdate: PostHogStatus['summary']
    indicatorColor: PostHogStatus['indicatorColor']
    onPress: () => void
}

function StatusRow({ look, statusUpdate, indicatorColor, onPress }: StatusRowProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    return (
        <Pressable44
            accessibilityRole="link"
            accessibilityLabel={
                statusUpdate
                    ? `PostHog status: ${statusUpdate}`
                    : indicatorColor
                      ? 'PostHog status: All systems operational'
                      : 'PostHog status'
            }
            pressedBackground={look.pressed}
            style={look.row}
            onPress={onPress}
            testID="nav-status"
        >
            {indicatorColor ? (
                <View style={styles.statusIcon}>
                    <View style={[styles.statusDot, { backgroundColor: colors[indicatorColor] }]} />
                </View>
            ) : (
                <GlobeIcon size={iconSizes.control} />
            )}
            <View style={styles.statusBody}>
                <Text style={styles.statusTitle}>PostHog status</Text>
                {statusUpdate ? (
                    <Text style={styles.statusSummary} numberOfLines={2}>
                        {statusUpdate}
                    </Text>
                ) : null}
            </View>
            <ExternalLinkIcon size={iconSizes.small} color={colors.tertiary} />
        </Pressable44>
    )
}

export function NavMenu({
    visible,
    glass = false,
    projectName,
    organizationName,
    editPins,
    navList,
    onClose,
    onSettings,
    status: { summary: statusUpdate, indicatorColor },
    onOpenStatus,
    onSignOut,
    confirmingSignOut,
    signOutPending,
    signOutError,
    onCancelSignOut,
    onConfirmSignOut,
}: NavMenuProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    const insets = useScreenInsets()
    const look = useMenuLook(glass)
    const cardStyle = useFloatingMenuStyle(topOffset(insets, look.top), look.width)
    const [pickingProject, setPickingProject] = useState(false)

    useEffect(() => {
        if (!visible) {
            setPickingProject(false)
        }
    }, [visible])

    const openPicker = (): void => {
        track('mobile_project_picker_opened')
        setPickingProject(true)
    }
    const openSettings = (): void => {
        track('mobile_settings_opened', { from: 'nav_menu' })
        onSettings()
    }
    const switchProject = (projectId: number): void => {
        useAuthStore.getState().selectProject(projectId, 'nav_menu')
        onClose()
    }

    return (
        <>
            <FloatingCard
                visible={visible && !pickingProject}
                onClose={onClose}
                transformOrigin="top right"
                initialScale={look.initialScale}
                scrimColor={look.scrimColor}
                accessibilityLabel="Menu"
                testID="nav-menu"
                style={[look.card, cardStyle]}
                surface={look.surface}
            >
                <ScrollView keyboardShouldPersistTaps="handled">
                    <Pressable44
                        onPress={openPicker}
                        disabled={signOutPending}
                        accessibilityLabel={[projectName || 'Choose a project', organizationName]
                            .filter(Boolean)
                            .join(', ')}
                        accessibilityHint="Switch project"
                        pressedBackground={look.pressed}
                        style={look.header}
                        testID="nav-project"
                    >
                        <View style={styles.labels}>
                            <Text style={styles.project} numberOfLines={1}>
                                {projectName || 'Choose a project'}
                            </Text>
                            {organizationName ? (
                                <Text numberOfLines={1} style={styles.organization}>
                                    {organizationName}
                                </Text>
                            ) : null}
                        </View>

                        <ChevronUpDownIcon size={iconSizes.small} color={colors.tertiary} />
                    </Pressable44>
                    <View style={look.divider} />
                    {confirmingSignOut ? (
                        <SignOutConfirm
                            from="nav_menu"
                            pending={signOutPending}
                            error={signOutError}
                            onCancel={onCancelSignOut}
                            onConfirm={onConfirmSignOut}
                            style={look.confirm}
                            testIDPrefix="nav"
                        />
                    ) : (
                        <>
                            <StatusRow
                                look={look}
                                statusUpdate={statusUpdate}
                                indicatorColor={indicatorColor}
                                onPress={onOpenStatus}
                            />
                            <View style={look.sectionDivider} />
                            {navList ? (
                                <>
                                    {navList.showInternalUsersToggle ? (
                                        <InternalUsersToggle testID="web-exclude-internal-users" />
                                    ) : null}
                                    {navList.pin ? (
                                        <MenuRow
                                            label={navList.pin.pinned ? 'Unpin from navigation' : 'Pin to navigation'}
                                            Icon={PinIcon}
                                            onPress={navList.pin.onToggle}
                                            look={look}
                                            testID={navList.pin.pinned ? 'nav-list-unpin' : 'nav-list-pin'}
                                        />
                                    ) : null}
                                    {navList.onOpenWeb ? (
                                        <MenuRow
                                            label="Open on web"
                                            Icon={ExternalLinkIcon}
                                            onPress={navList.onOpenWeb}
                                            look={look}
                                            testID="nav-list-open-web"
                                        />
                                    ) : null}
                                    <View style={look.sectionDivider} />
                                </>
                            ) : null}
                            {editPins ? (
                                <>
                                    <MenuRow
                                        label="Edit pins"
                                        Icon={GripIcon}
                                        onPress={editPins.onPress}
                                        disabled={editPins.disabled}
                                        look={look}
                                        testID="views-edit-pins"
                                    />
                                    <View style={look.sectionDivider} />
                                </>
                            ) : null}
                            <MenuRow
                                label="Settings"
                                Icon={SettingsIcon}
                                onPress={openSettings}
                                look={look}
                                testID="nav-settings"
                            />
                            <MenuRow
                                label="Sign out"
                                Icon={SignOutIcon}
                                onPress={onSignOut}
                                look={look}
                                testID="nav-sign-out"
                            />
                        </>
                    )}
                </ScrollView>
            </FloatingCard>
            <ProjectSheet visible={visible && pickingProject} onClose={onClose} onSelect={switchProject} />
        </>
    )
}

const useStyles = createStyles(({ colors }) => ({
    card: {
        right: 14,
        borderWidth: 1,
        borderColor: colors.hairline,
        paddingTop: 8,
        paddingHorizontal: 10,
        paddingBottom: 12,
    },
    glassCard: { borderWidth: 0, borderRadius: 28, paddingHorizontal: 0, paddingBottom: 8 },
    header: {
        minHeight: 52,
        paddingVertical: 12,
        flexDirection: 'row',
        alignItems: 'center',
        gap: 8,
        paddingHorizontal: 14,
        borderRadius: radii.menuRow,
    },
    labels: { flexShrink: 1 },
    organization: { ...type.meta, color: colors.secondary },
    project: {
        ...type.bodyStrong,
        color: colors.ink,
        flexShrink: 1,
    },
    divider: {
        height: 1,
        backgroundColor: colors.hairline,
        marginHorizontal: 4,
        marginBottom: 6,
    },
    sectionDivider: {
        marginTop: 6,
    },
    row: {
        minHeight: 52,
        paddingVertical: 12,
        flexDirection: 'row',
        alignItems: 'center',
        gap: 16,
        paddingHorizontal: 14,
        borderRadius: radii.menuRow,
    },
    statusIcon: { width: iconSizes.control, alignItems: 'center' },
    statusDot: { width: 10, height: 10, borderRadius: 5 },
    statusBody: { flex: 1 },
    statusTitle: { ...type.menuRow, color: colors.ink },
    statusSummary: { ...type.meta, color: colors.muted },
    rowLabel: {
        ...type.menuRow,
        color: colors.ink,
        flex: 1,
    },
    rowLabelDisabled: {
        color: colors.disabled,
    },
    // An inset platter keeps the pressed row inside the rounded corners of the card.
    glassRow: {
        minHeight: 46,
        paddingVertical: 11,
        marginHorizontal: 6,
        paddingHorizontal: 12,
        gap: 13,
    },
    glassDivider: {
        marginHorizontal: 18,
        marginTop: 6,
        marginBottom: 6,
        backgroundColor: `${colors.ink}1F`,
    },
    confirm: {
        paddingHorizontal: 14,
        paddingTop: 8,
    },
    glassConfirm: { paddingHorizontal: 18 },
}))
