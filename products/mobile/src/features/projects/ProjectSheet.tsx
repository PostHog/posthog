import { type ReactElement, type ReactNode, useEffect, useMemo, useState } from 'react'
import { ActivityIndicator, Keyboard, ScrollView, Text, TextInput, View } from 'react-native'

import { recentProjects } from '@/auth/account'
import { type AuthProject, type StoredAccount, useAuthStore } from '@/auth/authStore'
import { DEMO_PROJECT_NAME } from '@/demo/briefings'
import { useDemoMode } from '@/demo/demoMode'
import { AddAccountButton } from '@/features/accounts/AddAccountButton'
import { accountLabel } from '@/features/accounts/accountLabel'
import { useAccountSwitch } from '@/features/accounts/useAccountSwitch'
import { useOpenAddAccount } from '@/features/accounts/useOpenAddAccount'
import { Avatar } from '@/ui/Avatar'
import { FloatingCard } from '@/ui/FloatingCard'
import { CheckIcon } from '@/ui/icons/CheckIcon'
import { ChevronLeftIcon } from '@/ui/icons/ChevronLeftIcon'
import { ChevronRightIcon } from '@/ui/icons/ChevronRightIcon'
import { CloseIcon } from '@/ui/icons/CloseIcon'
import { SearchIcon } from '@/ui/icons/SearchIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useColors, useTheme } from '@/ui/theme'
import { iconSizes, inputReset, radii, type } from '@/ui/tokens'
import { useLiquidGlass } from '@/ui/useLiquidGlass'
import { usePickerCardStyle } from '@/ui/usePickerCardStyle'
import { useSceneDimensions } from '@/ui/useSceneDimensions'
import { bottomOffset, topOffset, useScreenInsets } from '@/ui/useScreenInsets'

import { AccountSection } from './AccountSection'
import { accountSections, filterProjects } from './projectList'

interface ProjectSheetProps {
    visible: boolean
    onClose: () => void
    onSelect: (projectId: number) => void
}

// Demo mode has no account, so the sheet lists the one sample project and keeps it selected.
const DEMO_PROJECT: AuthProject = { id: 0, name: DEMO_PROJECT_NAME, organizationId: 'demo', organizationName: '' }
const DEMO_PROJECTS = [DEMO_PROJECT]
const CLOSE_SIZE = 44
const ACTIONS_GAP = 8

interface ProjectRowProps {
    compact: boolean
    project: AuthProject
    selected: boolean
    onPress: () => void
}

function ProjectRow({ compact, project, selected, onPress }: ProjectRowProps): ReactElement {
    const glass = useLiquidGlass()
    const styles = useStyles(glass)
    const colors = useColors(glass)
    return (
        <Pressable44
            onPress={onPress}
            accessibilityRole="radio"
            accessibilityState={{ checked: selected }}
            accessibilityLabel={[project.name, project.organizationName].filter(Boolean).join(', ')}
            pressedBackground={colors.background}
            style={[styles.row, compact && { minHeight: 44 }]}
            testID={`project-sheet-${project.id}`}
        >
            {project.organizationName ? <Avatar name={project.organizationName} seed={project.organizationId} /> : null}
            <View style={styles.labels}>
                <Text style={styles.rowLabel} numberOfLines={1}>
                    {project.name}
                </Text>
                {project.organizationName ? (
                    <Text style={styles.subtitle} numberOfLines={1}>
                        {project.organizationName}
                    </Text>
                ) : null}
            </View>
            {selected ? <CheckIcon size={iconSizes.control} /> : null}
        </Pressable44>
    )
}

/**
 * The project switcher. With two or more accounts on the phone it lists every account's projects under the account,
 * and a project of another account switches to that account.
 */
export function ProjectSheet({ visible, onClose, onSelect }: ProjectSheetProps): ReactElement {
    const glass = useLiquidGlass()
    const styles = useStyles(glass)
    const { colors, scheme } = useTheme(glass)
    const insets = useScreenInsets()
    const { height: windowHeight } = useSceneDimensions()
    const top = topOffset(insets, 120)
    const compact = windowHeight < 480
    const demo = useDemoMode((state) => state.enabled)
    const accounts = useAuthStore((state) => state.accounts)
    const activeKey = useAuthStore((state) => state.activeAccountKey)
    const multi = !demo && accounts.length >= 2
    // With several accounts the card reaches down to the bottom edge, so more than one account header stays in view.
    const cardStyle = usePickerCardStyle(
        top,
        multi
            ? Math.max(320, windowHeight - top - bottomOffset(insets, 40))
            : Math.min(490, Math.max(300, windowHeight * 0.59))
    )
    const storeProjects = useAuthStore((state) => state.projects)
    const storeProjectId = useAuthStore((state) => state.projectId)
    const history = useAuthStore((state) => state.recentProjectIds)
    const organizations = useAuthStore((state) => state.organizations)
    const accountLoading = useAuthStore((state) => state.accountLoading)
    const accountError = useAuthStore((state) => state.accountError)
    const reloadAccount = useAuthStore((state) => state.reloadAccount)
    const [query, setQuery] = useState('')
    const [actionsWidth, setActionsWidth] = useState<number | null>(null)
    const accountSwitch = useAccountSwitch('nav_menu')
    const openAddAccount = useOpenAddAccount()

    const [page, setPage] = useState<'recent' | 'organizations' | 'projects'>('recent')
    const [organizationId, setOrganizationId] = useState<string | null>(null)

    function navigate(next: typeof page): void {
        Keyboard.dismiss()
        setQuery('')
        setPage(next)
    }

    function back(): void {
        if (page === 'recent') {
            onClose()
        } else {
            navigate(page === 'projects' ? 'organizations' : 'recent')
        }
    }

    useEffect(() => {
        if (!visible) {
            return
        }
        setQuery('')
        setPage('recent')
        setOrganizationId(null)
        // Picks up a project created on the web since launch.
        if (!demo && !useAuthStore.getState().accountLoading) {
            void reloadAccount()
        }
    }, [visible, demo, reloadAccount])

    const projects = demo ? DEMO_PROJECTS : storeProjects
    const projectId = demo ? DEMO_PROJECT.id : storeProjectId
    const needle = query.trim().toLowerCase()
    const organization = organizations.find((item) => item.id === organizationId)
    const title =
        page === 'recent'
            ? 'Switch project'
            : page === 'organizations'
              ? 'Organizations'
              : (organization?.name ?? 'Projects')
    const searchLabel =
        page === 'recent'
            ? 'Find an organization or project'
            : page === 'organizations'
              ? 'Find an organization'
              : 'Find a project'
    const showingRecent = page === 'recent' && !needle
    const matchingOrganizations = organizations.filter((item) => item.name.toLowerCase().includes(needle))
    let listedProjects: AuthProject[] = []
    if (showingRecent) {
        listedProjects = recentProjects(projects, [projectId, ...(demo ? [] : history)])
    } else if (page === 'projects') {
        listedProjects = projects.filter(
            (project) => project.organizationId === organizationId && project.name.toLowerCase().includes(needle)
        )
    } else if (page === 'recent') {
        listedProjects = filterProjects(projects, query)
    }

    const list = useMemo(() => accountSections(accounts, activeKey, query), [accounts, activeKey, query])
    const switching = accountSwitch.pending !== null

    const pick = (project: AuthProject): void => {
        if (project.id === projectId) {
            onClose()
            return
        }
        onSelect(project.id)
    }
    const addAccount = (reauth?: StoredAccount): void => {
        onClose()
        openAddAccount('project_card', reauth)
    }

    const retry = (
        <Pressable44
            onPress={() => void reloadAccount()}
            disabled={accountLoading}
            accessibilityState={{ busy: accountLoading, disabled: accountLoading }}
            pressedBackground={colors.sunken}
            style={styles.retry}
            testID="project-retry"
        >
            {accountLoading ? (
                <ActivityIndicator color={colors.ink} />
            ) : (
                <Text style={styles.retryText}>Try again</Text>
            )}
        </Pressable44>
    )

    // With several accounts a search drops the active account's section, and its load error with it.
    const refreshError =
        !demo && accountError && (projects.length > 0 || (multi && needle)) ? (
            <View style={styles.footer} testID="project-refresh-error">
                <Text style={styles.note}>Couldn't refresh the project list. {accountError}</Text>
                {retry}
            </View>
        ) : null
    // The compact title row shares its line with the search field, so it has no room for the label.
    const addAccountRoom = compact ? 0 : actionsWidth === null ? null : actionsWidth - CLOSE_SIZE - ACTIONS_GAP

    let content: ReactNode
    if (multi) {
        // The active account's state before it lists a project: loading, a load error, or no project to open.
        const activeEmpty = accountLoading ? (
            <ActivityIndicator color={colors.ink} style={styles.loading} accessibilityLabel="Loading projects" />
        ) : accountError ? (
            <View style={styles.loadError} testID="project-load-error">
                <Text style={styles.empty}>Couldn't load your projects. {accountError}</Text>
                {retry}
            </View>
        ) : (
            <Text style={styles.empty}>
                Your account has no projects you can open. Create one in PostHog on the web.
            </Text>
        )
        content = (
            <>
                {list.sections.map((section, index) => (
                    <View key={section.account.key} style={index > 0 ? styles.sectionDivider : undefined}>
                        <AccountSection
                            section={section}
                            label={accountLabel(section.account, accounts)}
                            compact={compact}
                            selectedProjectId={storeProjectId}
                            accountSwitch={accountSwitch}
                            onPickActive={pick}
                            onSignInAgain={addAccount}
                            empty={
                                section.active ? (
                                    activeEmpty
                                ) : (
                                    <Text style={styles.note}>This account has no projects you can open.</Text>
                                )
                            }
                        />
                    </View>
                ))}
                {needle && list.matches === 0 ? <Text style={styles.empty}>No projects match your search.</Text> : null}
                {list.skipped.map(({ account, state }) => (
                    <Text key={account.key} style={styles.note} testID="project-sheet-skipped">
                        {state === 'needs_sign_in'
                            ? `Projects in ${accountLabel(account, accounts)} show after you sign in again.`
                            : `Projects in ${accountLabel(account, accounts)} show after you switch to it.`}
                    </Text>
                ))}
                {refreshError}
            </>
        )
    } else if (!demo && projects.length === 0 && accountLoading) {
        content = <ActivityIndicator color={colors.ink} style={styles.loading} accessibilityLabel="Loading projects" />
    } else if (!demo && projects.length === 0 && accountError) {
        content = (
            <View style={styles.loadError} testID="project-load-error">
                <Text style={styles.empty}>Couldn't load your projects. {accountError}</Text>
                {retry}
            </View>
        )
    } else if (projects.length === 0 && page === 'recent') {
        content = (
            <Text style={styles.empty}>
                Your account has no projects you can open. Create one in PostHog on the web.
            </Text>
        )
    } else {
        content = (
            <>
                {showingRecent ? <Text style={[type.eyebrow, styles.organization]}>RECENT PROJECTS</Text> : null}
                {page === 'organizations'
                    ? matchingOrganizations.map((item) => (
                          <Pressable44
                              key={item.id}
                              accessibilityLabel={item.name}
                              style={styles.row}
                              pressedBackground={colors.background}
                              onPress={() => {
                                  setOrganizationId(item.id)
                                  navigate('projects')
                              }}
                          >
                              <Avatar name={item.name} seed={item.id} />
                              <Text style={[styles.rowLabel, styles.labels]} numberOfLines={1}>
                                  {item.name}
                              </Text>
                              <ChevronRightIcon size={iconSizes.inline} />
                          </Pressable44>
                      ))
                    : listedProjects.map((project) => (
                          <ProjectRow
                              compact={compact}
                              key={project.id}
                              project={project}
                              selected={project.id === projectId}
                              onPress={() => pick(project)}
                          />
                      ))}
                {page === 'organizations' && matchingOrganizations.length === 0 ? (
                    <Text style={styles.empty}>No organizations match your search.</Text>
                ) : null}
                {page !== 'organizations' && listedProjects.length === 0 ? (
                    <Text style={styles.empty}>
                        {needle ? 'No projects match your search.' : 'No accessible projects.'}
                    </Text>
                ) : null}
                {demo ? (
                    <Text style={styles.note}>
                        Demo mode shows sample reports. Turn it off in Settings to switch projects.
                    </Text>
                ) : (
                    refreshError
                )}
            </>
        )
    }

    return (
        <FloatingCard
            visible={visible}
            onClose={back}
            accessibilityLabel={title}
            testID="project-sheet"
            style={[styles.card, compact && styles.cardCompact, cardStyle]}
            glass={glass}
        >
            <View style={compact ? styles.controlsCompact : undefined}>
                <View style={[styles.header, compact && styles.headerCompact]}>
                    {page !== 'recent' ? (
                        <Pressable44 accessibilityLabel="Back" style={styles.close} onPress={back}>
                            <ChevronLeftIcon size={iconSizes.control} />
                        </Pressable44>
                    ) : null}
                    <Text style={styles.title} numberOfLines={1}>
                        {title}
                    </Text>
                    <View
                        style={[styles.headerActions, !compact && styles.headerActionsFill]}
                        onLayout={(event) => setActionsWidth(event.nativeEvent.layout.width)}
                        testID="project-sheet-header-actions"
                    >
                        {demo || page !== 'recent' ? null : (
                            <AddAccountButton
                                onPress={() => addAccount()}
                                disabled={switching}
                                room={addAccountRoom}
                                testID="project-sheet-add-account"
                            />
                        )}
                        <Pressable44
                            onPress={onClose}
                            accessibilityLabel="Close"
                            pressedBackground={colors.hairline}
                            style={styles.close}
                        >
                            <CloseIcon size={iconSizes.control} />
                        </Pressable44>
                    </View>
                </View>
                <View style={[styles.search, compact && styles.searchCompact]}>
                    <SearchIcon size={iconSizes.control} />
                    <TextInput
                        value={query}
                        onChangeText={setQuery}
                        placeholder={`${searchLabel}…`}
                        placeholderTextColor={colors.tertiary}
                        keyboardAppearance={scheme}
                        disableFullscreenUI
                        autoCorrect={false}
                        autoCapitalize="none"
                        style={styles.input}
                        accessibilityLabel={searchLabel}
                        testID="project-search"
                    />
                </View>
            </View>
            <ScrollView
                key={page}
                style={[styles.list, compact && { marginTop: 2 }]}
                keyboardShouldPersistTaps="handled"
                testID="project-sheet-list"
            >
                {content}
            </ScrollView>
            {showingRecent && !demo && !multi && organizations.length > 0 ? (
                <Pressable44
                    style={[styles.row, styles.browse]}
                    pressedBackground={colors.background}
                    onPress={() => navigate('organizations')}
                >
                    <Text style={[styles.rowLabel, styles.labels]}>Browse organizations</Text>
                    <ChevronRightIcon size={iconSizes.inline} />
                </Pressable44>
            ) : null}
        </FloatingCard>
    )
}

const useStyles = createStyles(({ colors }) => ({
    cardCompact: {
        paddingTop: 4,
        paddingBottom: 4,
    },
    controlsCompact: {
        flexDirection: 'row',
        alignItems: 'center',
        gap: 12,
    },
    headerCompact: {
        gap: 12,
    },
    searchCompact: {
        flex: 1,
        height: 44,
        marginTop: 0,
    },

    card: {
        left: 14,
        right: 14,
        paddingTop: 20,
        paddingHorizontal: 20,
        paddingBottom: 24,
    },
    header: {
        flexDirection: 'row',
        alignItems: 'center',
        gap: 8,
        justifyContent: 'space-between',
    },
    title: {
        flexShrink: 1,
        ...type.sheetTitle,
        color: colors.ink,
    },
    headerActions: {
        flexDirection: 'row',
        alignItems: 'center',
        gap: ACTIONS_GAP,
    },
    // Takes the rest of the row, so its measured width is the room for Add account whatever the button shows.
    // The minimum keeps the plus and the close button whole when large text widens the title.
    headerActionsFill: {
        flex: 1,
        justifyContent: 'flex-end',
        minWidth: CLOSE_SIZE * 2 + ACTIONS_GAP,
    },
    close: {
        width: CLOSE_SIZE,
        height: CLOSE_SIZE,
        borderRadius: CLOSE_SIZE / 2,
        backgroundColor: colors.sunken,
        alignItems: 'center',
        justifyContent: 'center',
    },
    search: {
        marginTop: 16,
        height: 48,
        flexDirection: 'row',
        alignItems: 'center',
        gap: 10,
        borderRadius: radii.pill,
        backgroundColor: colors.sunken,
        paddingHorizontal: 16,
    },
    input: {
        ...inputReset,
        flex: 1,
        minWidth: 0,
        ...type.input,
        color: colors.ink,
        paddingVertical: 0,
    },
    list: {
        marginTop: 8,
        flexGrow: 0,
        flexShrink: 1,
    },
    sectionDivider: {
        marginTop: 10,
        paddingTop: 4,
        borderTopWidth: 1,
        borderTopColor: colors.hairline,
    },
    organization: {
        color: colors.tertiary,
        paddingHorizontal: 4,
        paddingTop: 14,
        paddingBottom: 4,
    },
    row: {
        flexDirection: 'row',
        alignItems: 'center',
        gap: 14,
        minHeight: 56,
        paddingHorizontal: 4,
        borderRadius: radii.card,
    },
    rowLabel: {
        ...type.bodyStrong,
        color: colors.ink,
    },
    labels: { flex: 1, minWidth: 0 },
    subtitle: { ...type.meta, color: colors.secondary },
    browse: { borderTopWidth: 1, borderTopColor: colors.border, borderRadius: 0, marginTop: 4 },
    loading: {
        paddingVertical: 20,
    },
    empty: {
        paddingVertical: 28,
        textAlign: 'center',
        fontSize: 15,
        lineHeight: 21,
        color: colors.tertiary,
    },
    loadError: {
        alignItems: 'center',
        paddingBottom: 12,
    },
    footer: {
        alignItems: 'center',
        gap: 12,
        paddingBottom: 12,
    },
    note: {
        ...type.metaSmall,
        color: colors.muted,
        textAlign: 'center',
        paddingTop: 12,
        paddingHorizontal: 4,
    },
    // The minimum width keeps the pill the same size when the spinner replaces the label.
    retry: {
        height: 44,
        minWidth: 112,
        paddingHorizontal: 20,
        borderRadius: radii.pill,
        borderWidth: 1,
        borderColor: colors.border,
        alignItems: 'center',
        justifyContent: 'center',
    },
    retryText: {
        ...type.buttonSmall,
        color: colors.ink,
    },
}))
