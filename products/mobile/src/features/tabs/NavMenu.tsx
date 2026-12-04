import { type ComponentType, type ReactElement, useEffect, useState } from 'react'
import { ScrollView, Text, View } from 'react-native'
import { useAuthStore } from '@/auth/authStore'
import { useDemoMode } from '@/demo/demoMode'
import { AccountAvatar } from '@/features/accounts/AccountAvatar'
import { accountLabel } from '@/features/accounts/accountLabel'
import { ProjectSheet } from '@/features/projects/ProjectSheet'
import { InternalUsersToggle } from '@/features/settings/InternalUsersToggle'
import type { PostHogStatus } from '@/features/status/usePostHogStatus'
import { track } from '@/lib/analytics'
import { FloatingCard } from '@/ui/FloatingCard'
import { ChevronUpDownIcon } from '@/ui/icons/ChevronUpDownIcon'
import { ExternalLinkIcon } from '@/ui/icons/ExternalLinkIcon'
import { GlobeIcon } from '@/ui/icons/GlobeIcon'
import { GripIcon } from '@/ui/icons/GripIcon'
import { PinIcon } from '@/ui/icons/PinIcon'
import { SettingsIcon } from '@/ui/icons/SettingsIcon'
import { SignOutIcon } from '@/ui/icons/SignOutIcon'
import type { IconProps } from '@/ui/icons/types'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useColors } from '@/ui/theme'
import { iconSizes, radii, type } from '@/ui/tokens'
import { useFloatingMenuStyle } from '@/ui/useFloatingMenuStyle'
import { useLiquidGlass } from '@/ui/useLiquidGlass'
import { useSceneDimensions } from '@/ui/useSceneDimensions'
import { topOffset, useScreenInsets } from '@/ui/useScreenInsets'

import { SignOutConfirm } from '../settings/SignOutConfirm'
import type { TabHeaderSlot } from './tabHeaderStore'

interface NavMenuProps {
    visible: boolean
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
    /** With two or more accounts, swaps the confirmation for one that signs out of every account. */
    onSignOutAll: () => void
    /** Replaces the rows with the sign-out confirmation: for the active account, or for every account. */
    confirmingSignOut: 'one' | 'all' | null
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
    testID: string
}

function MenuRow({ label, Icon, disabled = false, onPress, testID }: MenuRowProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    return (
        <Pressable44
            onPress={onPress}
            disabled={disabled}
            accessibilityLabel={label}
            accessibilityState={{ disabled }}
            pressedBackground={colors.sunken}
            style={styles.row}
            testID={testID}
        >
            <Icon size={iconSizes.control} color={disabled ? colors.disabled : undefined} />
            <Text style={[styles.rowLabel, disabled && styles.rowLabelDisabled]}>{label}</Text>
        </Pressable44>
    )
}

export function NavMenu({
    visible,
    projectName,
    organizationName,
    editPins,
    navList,
    onClose,
    onSettings,
    status: { summary: statusUpdate, indicatorColor },
    onOpenStatus,
    onSignOut,
    onSignOutAll,
    confirmingSignOut,
    signOutPending,
    signOutError,
    onCancelSignOut,
    onConfirmSignOut,
}: NavMenuProps): ReactElement {
    const glass = useLiquidGlass()
    const colors = useColors(glass)
    const styles = useStyles(glass)
    const insets = useScreenInsets()
    const { width: windowWidth } = useSceneDimensions()
    // The handoff's 75% width is the content box; padding and border add 22pt.
    const width = Math.min(400, Math.round(windowWidth * 0.75) + 22)
    const cardStyle = useFloatingMenuStyle(topOffset(insets, 60), width)
    const [pickingProject, setPickingProject] = useState(false)
    const demo = useDemoMode((state) => state.enabled)
    const accounts = useAuthStore((state) => state.accounts)
    const activeKey = useAuthStore((state) => state.activeAccountKey)
    const active = accounts.find((account) => account.key === activeKey)
    const multi = !demo && accounts.length >= 2

    useEffect(() => {
        if (!visible) {
            setPickingProject(false)
        }
    }, [visible])

    const openPicker = (): void => {
        track('mobile_project_picker_opened', { account_count: accounts.length })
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
                accessibilityLabel="Menu"
                testID="nav-menu"
                style={[styles.card, cardStyle]}
                glass={glass}
            >
                <ScrollView keyboardShouldPersistTaps="handled">
                    <Pressable44
                        onPress={openPicker}
                        disabled={signOutPending}
                        accessibilityLabel={[
                            projectName || 'Choose a project',
                            organizationName,
                            multi && active ? accountLabel(active, accounts) : null,
                        ]
                            .filter(Boolean)
                            .join(', ')}
                        accessibilityHint="Switch project"
                        pressedBackground={colors.sunken}
                        style={styles.header}
                        testID="nav-project"
                    >
                        {multi && active ? <AccountAvatar account={active} size={22} /> : null}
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
                    <View style={styles.divider} />
                    {confirmingSignOut ? (
                        <SignOutConfirm
                            key={confirmingSignOut}
                            from="nav_menu"
                            target={confirmingSignOut === 'all' ? 'all' : (activeKey ?? '')}
                            pending={signOutPending}
                            error={signOutError}
                            onCancel={onCancelSignOut}
                            onConfirm={onConfirmSignOut}
                            secondary={
                                confirmingSignOut === 'one' && multi
                                    ? {
                                          label: 'Sign out of all accounts',
                                          onPress: onSignOutAll,
                                          testID: 'nav-sign-out-all',
                                      }
                                    : null
                            }
                            style={styles.confirm}
                            testIDPrefix="nav"
                        />
                    ) : (
                        <>
                            <Pressable44
                                accessibilityRole="link"
                                accessibilityLabel={
                                    statusUpdate
                                        ? `PostHog status: ${statusUpdate}`
                                        : indicatorColor
                                          ? 'PostHog status: All systems operational'
                                          : 'PostHog status'
                                }
                                pressedBackground={colors.sunken}
                                style={styles.row}
                                onPress={onOpenStatus}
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
                            <View style={[styles.divider, styles.sectionDivider]} />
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
                                            testID={navList.pin.pinned ? 'nav-list-unpin' : 'nav-list-pin'}
                                        />
                                    ) : null}
                                    {navList.onOpenWeb ? (
                                        <MenuRow
                                            label="Open on web"
                                            Icon={ExternalLinkIcon}
                                            onPress={navList.onOpenWeb}
                                            testID="nav-list-open-web"
                                        />
                                    ) : null}
                                    <View style={[styles.divider, styles.sectionDivider]} />
                                </>
                            ) : null}
                            {editPins ? (
                                <>
                                    <MenuRow
                                        label="Edit pins"
                                        Icon={GripIcon}
                                        onPress={editPins.onPress}
                                        disabled={editPins.disabled}
                                        testID="views-edit-pins"
                                    />
                                    <View style={[styles.divider, styles.sectionDivider]} />
                                </>
                            ) : null}
                            <MenuRow
                                label="Settings"
                                Icon={SettingsIcon}
                                onPress={openSettings}
                                testID="nav-settings"
                            />
                            <MenuRow label="Sign out" Icon={SignOutIcon} onPress={onSignOut} testID="nav-sign-out" />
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
    confirm: {
        paddingHorizontal: 14,
        paddingTop: 8,
    },
}))
