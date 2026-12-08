import { Menu } from '@base-ui/react/menu'
import { useActions, useValues } from 'kea'
import { ComponentProps } from 'react'

import {
    IconDatabase,
    IconGear,
    IconLeave,
    IconPeople,
    IconPlus,
    IconPlusSmall,
    IconReceipt,
    IconSort,
    IconServer,
    IconShieldLock,
    IconToggle,
} from '@posthog/icons'

import { navSwitchLogic } from 'lib/components/NavSwitch/navSwitchLogic'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { IconBurst } from 'lib/lemon-ui/icons'
import { Link } from 'lib/lemon-ui/Link/Link'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture/ProfilePicture'
import { ScrollableShadows } from 'lib/lemon-ui/ScrollableShadows/ScrollableShadows'
import { UploadedLogo } from 'lib/lemon-ui/UploadedLogo/UploadedLogo'
import { billingLogic } from 'lib/logic/billing/billingLogic'
import { inviteLogic } from 'lib/logic/inviteLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { ButtonPrimitive } from 'lib/ui/Button/ButtonPrimitives'
import { DropdownMenuSeparator } from 'lib/ui/DropdownMenu/DropdownMenu'
import { Label } from 'lib/ui/Label/Label'
import { MenuOpenIndicator } from 'lib/ui/Menus/Menus'
import { useSubmenuSafeTriangle } from 'lib/ui/Menus/useSubmenuSafeTriangle'
import { cn } from 'lib/utils/css-classes'
import { eventUsageLogic } from 'lib/utils/eventUsageLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { projectLogic } from 'scenes/projectLogic'
import { isAuthenticatedTeam, teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { globalModalsLogic } from '~/layout/globalModalsLogic'
import { NewEventsTableControls } from '~/layout/navigation/NewEventsTableControls'
import { AvailableFeature } from '~/types'

import { RenderKeybind } from '../Shortcuts/RenderKeybind'
import { keyBinds } from '../Shortcuts/shortcuts'
import { upgradeModalLogic } from '../UpgradeModal/upgradeModalLogic'
import { newAccountMenuLogic } from './newAccountMenuLogic'
import { OrgModal } from './OrgModal'
import { OrgSwitcher } from './OrgSwitcher'
import { pendingInvitesLogic } from './pendingInvitesLogic'
import { ProjectLogo } from './ProjectLogo'
import { PendingInviteDot } from './ProjectMenu'
import { ProjectModal } from './ProjectModal'
import { ProjectSwitcher } from './ProjectSwitcher'
import { signedInAccountsLogic } from './signedInAccountsLogic'

interface AccountMenuProps {
    isLayoutNavCollapsed?: boolean
    renderTrigger?: ComponentProps<typeof Menu.Trigger>['render']
    side?: ComponentProps<typeof Menu.Positioner>['side']
    align?: ComponentProps<typeof Menu.Positioner>['align']
    sideOffset?: number
}

export function NewAccountMenu({
    isLayoutNavCollapsed = false,
    renderTrigger,
    side,
    align,
    sideOffset = 4,
}: AccountMenuProps): JSX.Element {
    const { user } = useValues(userLogic)
    const { isCloudOrDev } = useValues(preflightLogic)
    const { showInviteModal } = useActions(inviteLogic)
    const { reportInviteMembersButtonClicked } = useActions(eventUsageLogic)
    const { logout } = useActions(userLogic)
    const accountSwitchingEnabled = useFeatureFlag('ACCOUNT_SWITCHING')
    const { otherAccounts, accountLimitReason } = useValues(signedInAccountsLogic)
    const { switchAccount, addAccount } = useActions(signedInAccountsLogic)
    const { currentTeam } = useValues(teamLogic)
    const { currentProject } = useValues(projectLogic)
    const { isAccountMenuOpen } = useValues(newAccountMenuLogic)
    const { setAccountMenuOpen } = useActions(newAccountMenuLogic)
    const { pendingInvites } = useValues(pendingInvitesLogic)
    const hasPendingInvites = pendingInvites.length > 0
    const { preflight } = useValues(preflightLogic)
    const { currentOrganization, currentOrganizationProjectCount, projectCreationForbiddenReason } =
        useValues(organizationLogic)
    const { billingEntryUrl } = useValues(billingLogic)
    const { guardAvailableFeature } = useValues(upgradeModalLogic)
    const { showCreateProjectModal } = useActions(globalModalsLogic)
    const { showCreateOrganizationModal } = useActions(globalModalsLogic)
    const projectSubmenu = useSubmenuSafeTriangle()
    const organizationSubmenu = useSubmenuSafeTriangle()
    const { switchAvailable, switchLabel } = useValues(navSwitchLogic)
    const { switchNav } = useActions(navSwitchLogic)

    const projectNameStartsWithEmoji = currentTeam?.name?.match(/^\p{Extended_Pictographic}/u) !== null
    const projectNameWithoutFirstEmoji = projectNameStartsWithEmoji
        ? currentTeam?.name?.replace(/^\p{Extended_Pictographic}/u, '').trimStart()
        : currentTeam?.name

    return (
        <>
            <Menu.Root open={isAccountMenuOpen} onOpenChange={setAccountMenuOpen}>
                <Menu.Trigger
                    render={
                        renderTrigger ??
                        ((props) => (
                            <ButtonPrimitive
                                {...props}
                                iconOnly={isLayoutNavCollapsed}
                                className={cn('relative flex-1 py-1 min-w-0 group', {
                                    'pl-[3px] pr-1 gap-[2px]': !isLayoutNavCollapsed,
                                })}
                                data-attr="new-account-menu-button"
                                tooltip={
                                    <div className="flex flex-col gap-1">
                                        <div>
                                            Account menu
                                            <RenderKeybind keybind={[keyBinds.newAccountMenu]} className="ml-1" />
                                        </div>
                                        <div>
                                            Organization:{' '}
                                            {currentOrganization ? currentOrganization.name : 'Select organization'}
                                        </div>
                                        <div>Project: {currentTeam ? currentTeam.name : 'Select project'}</div>
                                        {hasPendingInvites && <div>You have a pending invitation</div>}
                                    </div>
                                }
                            >
                                {currentOrganization ? (
                                    <UploadedLogo
                                        name={currentOrganization.name}
                                        entityId={currentOrganization.id}
                                        mediaId={currentOrganization.logo_media_id}
                                        size="small"
                                    />
                                ) : (
                                    <UploadedLogo name="?" entityId="" mediaId="" size="xsmall" />
                                )}
                                {!isLayoutNavCollapsed && (
                                    <span className="truncate text-secondary group-hover:text-primary">
                                        {isAuthenticatedTeam(currentTeam)
                                            ? (projectNameWithoutFirstEmoji ?? 'Project')
                                            : 'Account menu'}
                                    </span>
                                )}
                                {hasPendingInvites && (
                                    <PendingInviteDot
                                        className={isLayoutNavCollapsed ? 'absolute top-0 right-0' : 'ml-1 mr-0.5'}
                                    />
                                )}
                            </ButtonPrimitive>
                        ))
                    }
                />

                <Menu.Portal>
                    <Menu.Backdrop className="fixed inset-0 z-[var(--z-modal)]" />

                    <Menu.Positioner className="z-[var(--z-popover)]" side={side} align={align} sideOffset={sideOffset}>
                        <Menu.Popup className="primitive-menu-content max-h-[calc(var(--available-height)-4px)] min-w-[250px] w-full">
                            <ScrollableShadows
                                direction="vertical"
                                styledScrollbars
                                className="flex flex-col gap-px overflow-x-hidden"
                                innerClassName="primitive-menu-content-inner p-1 "
                            >
                                <Label intent="menu" className="pl-2 relative">
                                    Project
                                    <ButtonPrimitive
                                        iconOnly
                                        tooltip="Create a new project"
                                        size="xs"
                                        className="absolute -right-[2px] -top-[2px]"
                                        data-attr="new-account-menu-create-project-icon-button"
                                        disabledReasons={
                                            projectCreationForbiddenReason
                                                ? { [projectCreationForbiddenReason]: true }
                                                : undefined
                                        }
                                        onClick={() => {
                                            guardAvailableFeature(
                                                AvailableFeature.ORGANIZATIONS_PROJECTS,
                                                () => {
                                                    setAccountMenuOpen(false)
                                                    showCreateProjectModal()
                                                },
                                                { currentUsage: currentOrganizationProjectCount }
                                            )
                                        }}
                                    >
                                        <IconPlusSmall className="text-tertiary size-4" />
                                    </ButtonPrimitive>
                                </Label>
                                <DropdownMenuSeparator />

                                {isAuthenticatedTeam(currentTeam) && (
                                    <Menu.SubmenuRoot>
                                        <Menu.SubmenuTrigger
                                            openOnHover={false}
                                            ref={projectSubmenu.triggerRef}
                                            render={
                                                <ButtonPrimitive
                                                    menuItem
                                                    data-attr="new-account-menu-all-projects-button"
                                                >
                                                    <ProjectLogo
                                                        name={currentTeam.name}
                                                        projectId={currentTeam.project_id}
                                                        mediaId={currentProject?.logo_media_id}
                                                        size="xsmall"
                                                    />
                                                    <span className="truncate font-semibold">
                                                        {currentTeam ? projectNameWithoutFirstEmoji : 'Select project'}
                                                    </span>
                                                    <MenuOpenIndicator intent="sub" className="ml-auto" />
                                                </ButtonPrimitive>
                                            }
                                        />
                                        <Menu.Portal>
                                            <Menu.Positioner
                                                className="z-[var(--z-popover)]"
                                                collisionPadding={{ top: 50, bottom: 50 }}
                                            >
                                                <Menu.Popup
                                                    ref={projectSubmenu.popupRef}
                                                    className="primitive-menu-content w-min max-w-[var(--available-width)]"
                                                >
                                                    {/* We need to add a div here to prevent the keydown event from bubbling up to the menu. */}
                                                    <div onKeyDown={(e) => e.stopPropagation()}>
                                                        <ProjectSwitcher dialog={false} />
                                                    </div>
                                                </Menu.Popup>
                                            </Menu.Positioner>
                                        </Menu.Portal>
                                    </Menu.SubmenuRoot>
                                )}

                                <Menu.Item
                                    onClick={() => {
                                        showInviteModal()
                                        reportInviteMembersButtonClicked()
                                    }}
                                    render={
                                        <ButtonPrimitive
                                            menuItem
                                            tooltip="Invite members"
                                            tooltipPlacement="right"
                                            data-attr="new-account-menu-invite-team-members-button"
                                        >
                                            <IconPlusSmall />
                                            Invite members
                                        </ButtonPrimitive>
                                    }
                                />

                                {currentTeam && (
                                    <Menu.Item
                                        render={
                                            <Link
                                                buttonProps={{
                                                    menuItem: true,
                                                }}
                                                tooltip="Project settings"
                                                tooltipPlacement="right"
                                                data-attr="new-account-menu-project-settings-button"
                                                to={urls.project(currentTeam.id, urls.settings('project'))}
                                            >
                                                <IconGear />
                                                Project settings
                                            </Link>
                                        }
                                    />
                                )}

                                <Label intent="menu" className="px-2 mt-2 relative">
                                    Organization
                                    {preflight?.can_create_org && (
                                        <ButtonPrimitive
                                            iconOnly
                                            tooltip="Create a new organization"
                                            size="xs"
                                            className="absolute right-0 -top-1 p-0"
                                            data-attr="new-account-menu-create-organization-icon-button"
                                            onClick={() => {
                                                guardAvailableFeature(
                                                    AvailableFeature.ORGANIZATIONS_PROJECTS,
                                                    () => {
                                                        setAccountMenuOpen(false)
                                                        showCreateOrganizationModal()
                                                    },
                                                    { guardOnCloud: false }
                                                )
                                            }}
                                        >
                                            <IconPlusSmall className="text-tertiary size-4" />
                                        </ButtonPrimitive>
                                    )}
                                </Label>
                                <DropdownMenuSeparator />
                                <Menu.SubmenuRoot>
                                    <Menu.SubmenuTrigger
                                        openOnHover={false}
                                        ref={organizationSubmenu.triggerRef}
                                        render={
                                            <ButtonPrimitive
                                                menuItem
                                                data-attr="new-account-menu-all-organizations-button"
                                            >
                                                {currentOrganization ? (
                                                    <UploadedLogo
                                                        name={currentOrganization.name}
                                                        entityId={currentOrganization.id}
                                                        mediaId={currentOrganization.logo_media_id}
                                                        size="xsmall"
                                                    />
                                                ) : (
                                                    <UploadedLogo name="?" entityId="" mediaId="" size="xsmall" />
                                                )}
                                                <span className="truncate font-semibold">
                                                    {currentOrganization
                                                        ? currentOrganization.name
                                                        : 'Select organization'}
                                                </span>
                                                {hasPendingInvites && <PendingInviteDot className="mr-0.5" />}
                                                <MenuOpenIndicator intent="sub" className="ml-auto" />
                                            </ButtonPrimitive>
                                        }
                                    />
                                    <Menu.Portal>
                                        <Menu.Positioner
                                            className="z-[var(--z-popover)]"
                                            collisionPadding={{ top: 50, bottom: 50 }}
                                        >
                                            <Menu.Popup
                                                ref={organizationSubmenu.popupRef}
                                                className="primitive-menu-content w-min max-w-[var(--available-width)]"
                                            >
                                                {/* We need to add a div here to prevent the keydown event from bubbling up to the menu. */}
                                                <div onKeyDown={(e) => e.stopPropagation()}>
                                                    <OrgSwitcher dialog={false} />
                                                </div>
                                            </Menu.Popup>
                                        </Menu.Positioner>
                                    </Menu.Portal>
                                </Menu.SubmenuRoot>

                                {isCloudOrDev && billingEntryUrl ? (
                                    <Menu.Item
                                        render={(props) => (
                                            <Link
                                                {...props}
                                                to={billingEntryUrl}
                                                buttonProps={{
                                                    className: 'flex items-center gap-2',
                                                    menuItem: true,
                                                    truncate: true,
                                                }}
                                            >
                                                <IconReceipt />
                                                Billing & usage
                                            </Link>
                                        )}
                                    />
                                ) : null}

                                <Menu.Item
                                    render={(props) => (
                                        <Link
                                            {...props}
                                            to={urls.settings('organization')}
                                            buttonProps={{
                                                menuItem: true,
                                            }}
                                            tooltip="Organization settings"
                                            tooltipPlacement="right"
                                            data-attr="new-account-menu-organization-settings-button"
                                        >
                                            <IconGear />
                                            Organization settings
                                        </Link>
                                    )}
                                />

                                {user?.is_staff && (
                                    <>
                                        <Label intent="menu" className="px-2 mt-2">
                                            Staff
                                        </Label>
                                        <DropdownMenuSeparator />
                                        <Menu.Item
                                            render={(props) => (
                                                <Link
                                                    {...props}
                                                    to="/admin/"
                                                    buttonProps={{
                                                        menuItem: true,
                                                    }}
                                                    data-attr="new-account-menu-django-admin"
                                                    disableClientSideRouting
                                                >
                                                    <IconShieldLock />
                                                    Django admin
                                                </Link>
                                            )}
                                        />
                                        <Menu.Item
                                            render={(props) => (
                                                <Link
                                                    {...props}
                                                    to={urls.instanceStatus()}
                                                    buttonProps={{
                                                        menuItem: true,
                                                    }}
                                                    data-attr="new-account-menu-instance-panel"
                                                >
                                                    <IconServer />
                                                    Instance panel
                                                </Link>
                                            )}
                                        />
                                        <Menu.Item
                                            render={(props) => (
                                                <Link
                                                    {...props}
                                                    to={urls.featureFlagsStaffTools()}
                                                    buttonProps={{
                                                        menuItem: true,
                                                    }}
                                                    data-attr="new-account-menu-flags-staff-tools"
                                                >
                                                    <IconToggle />
                                                    Flags staff tools
                                                </Link>
                                            )}
                                        />
                                        <Menu.Item
                                            render={(props) => (
                                                <Link
                                                    {...props}
                                                    to={urls.cohortsStaffTools()}
                                                    buttonProps={{
                                                        menuItem: true,
                                                    }}
                                                    data-attr="new-account-menu-cohorts-staff-tools"
                                                >
                                                    <IconPeople />
                                                    Cohorts staff tools
                                                </Link>
                                            )}
                                        />
                                        <Menu.Item
                                            render={(props) => (
                                                <Link
                                                    {...props}
                                                    to={urls.experimentsStaffTools()}
                                                    buttonProps={{
                                                        menuItem: true,
                                                    }}
                                                    // Stable autocapture contract: name stays query-performance even though the label and route are now experiments staff tools
                                                    data-attr="new-account-menu-query-performance"
                                                >
                                                    <IconDatabase />
                                                    Experiments staff tools
                                                </Link>
                                            )}
                                        />
                                    </>
                                )}
                                <NewEventsTableControls />

                                {switchAvailable && (
                                    <Menu.Item
                                        onClick={() => switchNav('account_menu')}
                                        render={
                                            <ButtonPrimitive menuItem data-attr="new-account-menu-nav-switch">
                                                <IconBurst />
                                                {switchLabel}
                                            </ButtonPrimitive>
                                        }
                                    />
                                )}

                                <Label intent="menu" className="px-2 mt-2">
                                    Account
                                </Label>
                                <DropdownMenuSeparator />
                                <div className="flex items-center gap-0.5">
                                    <Menu.Item
                                        render={(props) => (
                                            <Link
                                                {...props}
                                                to={urls.settings(user?.organization?.id ? 'user' : 'user-danger-zone')}
                                                className="flex-1 min-w-0"
                                                buttonProps={{
                                                    className: 'flex items-center gap-2 h-fit',
                                                    menuItem: true,
                                                    truncate: true,
                                                }}
                                                tooltip="User settings"
                                                tooltipPlacement="right"
                                                data-attr="new-account-menu-account-owner-button"
                                            >
                                                <ProfilePicture user={user} size="xs" />
                                                <span className="flex flex-col truncate">
                                                    <span className="font-semibold truncate">{user?.first_name}</span>
                                                    <span className="text-tertiary text-xs truncate">
                                                        {user?.email}
                                                    </span>
                                                </span>
                                            </Link>
                                        )}
                                    />
                                    {otherAccounts.length > 0 ? (
                                        <Menu.SubmenuRoot>
                                            <Menu.SubmenuTrigger
                                                openOnHover={false}
                                                render={
                                                    <ButtonPrimitive
                                                        iconOnly
                                                        tooltip="Switch account"
                                                        tooltipPlacement="right"
                                                        aria-label="Switch account"
                                                        data-attr="new-account-menu-switch-account"
                                                    >
                                                        <IconSort />
                                                    </ButtonPrimitive>
                                                }
                                            />
                                            <Menu.Portal>
                                                <Menu.Positioner className="z-[var(--z-popover)]">
                                                    <Menu.Popup className="primitive-menu-content min-w-56 max-w-[var(--available-width)]">
                                                        <Label intent="menu" className="px-2">
                                                            Switch to
                                                        </Label>
                                                        {otherAccounts.map((account) => (
                                                            <Menu.Item
                                                                key={account.id}
                                                                onClick={() => switchAccount(account, urls.default())}
                                                                render={
                                                                    <ButtonPrimitive
                                                                        menuItem
                                                                        className="flex items-center gap-2 h-fit ph-no-capture"
                                                                        data-attr="new-account-menu-switch-to-account"
                                                                    >
                                                                        <ProfilePicture
                                                                            name={
                                                                                account.first_name ||
                                                                                account.email.split('@')[0]
                                                                            }
                                                                            size="xs"
                                                                        />
                                                                        <span className="flex flex-col truncate">
                                                                            <span className="truncate">
                                                                                {account.first_name || account.email}
                                                                            </span>
                                                                            {account.first_name && (
                                                                                <span className="text-tertiary text-xs truncate">
                                                                                    {account.email}
                                                                                </span>
                                                                            )}
                                                                        </span>
                                                                    </ButtonPrimitive>
                                                                }
                                                            />
                                                        ))}
                                                        {accountSwitchingEnabled && (
                                                            <>
                                                                <DropdownMenuSeparator />
                                                                <Menu.Item
                                                                    onClick={() => addAccount()}
                                                                    disabled={!!accountLimitReason}
                                                                    render={
                                                                        <ButtonPrimitive
                                                                            menuItem
                                                                            disabledReasons={
                                                                                accountLimitReason
                                                                                    ? { [accountLimitReason]: true }
                                                                                    : undefined
                                                                            }
                                                                            tooltipPlacement="right"
                                                                            data-attr="new-account-menu-add-account-button"
                                                                        >
                                                                            <IconPlus />
                                                                            Add another account
                                                                        </ButtonPrimitive>
                                                                    }
                                                                />
                                                            </>
                                                        )}
                                                    </Menu.Popup>
                                                </Menu.Positioner>
                                            </Menu.Portal>
                                        </Menu.SubmenuRoot>
                                    ) : (
                                        accountSwitchingEnabled && (
                                            <Menu.Item
                                                onClick={() => addAccount()}
                                                render={
                                                    <ButtonPrimitive
                                                        iconOnly
                                                        tooltip="Add another account"
                                                        tooltipPlacement="right"
                                                        aria-label="Add another account"
                                                        data-attr="new-account-menu-add-account-button"
                                                    >
                                                        <IconPlus />
                                                    </ButtonPrimitive>
                                                }
                                            />
                                        )
                                    )}
                                </div>

                                <Menu.Item
                                    onClick={() => logout()}
                                    render={
                                        <ButtonPrimitive menuItem data-attr="new-account-menu-logout-button">
                                            <IconLeave />
                                            Log out
                                        </ButtonPrimitive>
                                    }
                                />
                            </ScrollableShadows>
                        </Menu.Popup>
                    </Menu.Positioner>
                </Menu.Portal>
            </Menu.Root>

            <ProjectModal />
            <OrgModal />
        </>
    )
}
