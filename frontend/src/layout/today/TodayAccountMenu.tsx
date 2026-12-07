import { useActions, useMountedLogic, useValues } from 'kea'

import { IconExternal, IconGear, IconLeave, IconPlus } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuCheckboxItem,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
    cn,
} from '@posthog/quill'

import { newAccountMenuLogic } from 'lib/components/Account/newAccountMenuLogic'
import { signedInAccountsLogic } from 'lib/components/Account/signedInAccountsLogic'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture/ProfilePicture'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { newEventsTableLogic } from '~/layout/navigation/newEventsTableLogic'

import { TodayHelpMenuItems } from './TodayHelpMenuItems'
import { todayHelpMenuRedirectLogic } from './todayHelpMenuRedirectLogic'
import { todayMenuLinkItem } from './todayMenuLinkItem'
import { SEVERITY_INDICATOR } from './todayRailSeverity'
import { todayRailStatusLogic } from './todayRailStatusLogic'
import { todayShellLogic } from './todayShellLogic'
import { TodayStaffSubMenu } from './TodayStaffSubMenu'

// The menu has a fixed width, so long labels wrap instead of running past its edge.
// The label span sets `whitespace-normal` because the row's own `whitespace-nowrap` wins over a class on the row.
const WRAPPING_ITEM_CLASS = 'h-auto items-start py-1.5 text-start'

/** The account menu, on the rail or in the phone layout's sidebar footer. */
export function TodayAccountMenu({ placement = 'rail' }: { placement?: 'rail' | 'phone-footer' }): JSX.Element {
    useMountedLogic(todayHelpMenuRedirectLogic)
    const { user } = useValues(userLogic)
    const { logout } = useActions(userLogic)
    const accountSwitchingEnabled = useFeatureFlag('ACCOUNT_SWITCHING')
    const { otherAccounts, accountLimitReason } = useValues(signedInAccountsLogic)
    const { switchAccount, addAccount } = useActions(signedInAccountsLogic)
    const { isAccountMenuOpen } = useValues(newAccountMenuLogic)
    const { setAccountMenuOpen } = useActions(newAccountMenuLogic)
    const { newEventsTableAvailable, newEventsTableEnabled } = useValues(newEventsTableLogic)
    const { setNewEventsTable, openEventsTableTab } = useActions(newEventsTableLogic)
    const { helpSeverity, helpLabel } = useValues(todayRailStatusLogic)
    const { activePane, railIconOnly } = useValues(todayShellLogic)
    const compact = railIconOnly && placement !== 'phone-footer'
    const { clickRailPane } = useActions(todayShellLogic)

    return (
        <DropdownMenu open={isAccountMenuOpen} onOpenChange={setAccountMenuOpen}>
            <DropdownMenuTrigger
                render={
                    <Button
                        size="icon"
                        aria-label={helpLabel('Account menu')}
                        indicator={SEVERITY_INDICATOR[helpSeverity]}
                        className={cn(
                            'rounded-md [--quill-button-indicator-ring:var(--chrome)] data-[popup-open]:bg-[var(--fill-selected)]',
                            compact ? 'size-8' : 'size-10'
                        )}
                        data-attr="new-account-menu-button"
                    >
                        <ProfilePicture user={user} size={compact ? 'sm' : 'md'} />
                    </Button>
                }
            />
            <DropdownMenuContent side={placement === 'phone-footer' ? 'top' : 'right'} align="end" className="w-64">
                <DropdownMenuItem
                    render={todayMenuLinkItem(urls.settings(user?.organization?.id ? 'user' : 'user-danger-zone'))}
                    className="h-auto py-1.5"
                    data-attr="today-rail-user-settings"
                >
                    <ProfilePicture user={user} size="xs" />
                    <span className="flex flex-col items-start min-w-0 text-left">
                        <span className="truncate font-semibold">{user?.first_name}</span>
                        <span className="truncate text-xs text-secondary">{user?.email}</span>
                    </span>
                </DropdownMenuItem>
                {otherAccounts.map((account) => (
                    <DropdownMenuItem
                        key={account.id}
                        onClick={() => switchAccount(account, urls.default())}
                        className="h-auto py-1.5"
                        data-attr="today-rail-switch-to-account"
                    >
                        <ProfilePicture user={account} size="xs" />
                        <span className="flex flex-col items-start min-w-0 text-left">
                            <span className="truncate">{account.first_name || account.email}</span>
                            {account.first_name && (
                                <span className="truncate text-xs text-secondary">{account.email}</span>
                            )}
                        </span>
                    </DropdownMenuItem>
                ))}
                {accountSwitchingEnabled && (
                    <DropdownMenuItem
                        onClick={() => addAccount()}
                        disabled={!!accountLimitReason}
                        description={accountLimitReason ? 'Log out of an account to add another' : undefined}
                        data-attr="new-account-menu-add-account-button"
                    >
                        <IconPlus />
                        Add another account
                    </DropdownMenuItem>
                )}
                <DropdownMenuSeparator />
                <DropdownMenuItem
                    render={todayMenuLinkItem(urls.settings('project'))}
                    onClick={(event) => {
                        event.preventDefault()
                        clickRailPane('settings')
                    }}
                    aria-current={activePane === 'settings' ? 'page' : undefined}
                    // pinned: autocapture `data-attr` kept from the Settings rail tile this item replaced.
                    data-attr="today-settings"
                >
                    <IconGear />
                    Settings
                </DropdownMenuItem>
                <DropdownMenuSeparator />
                <TodayHelpMenuItems />
                {user?.is_staff && <TodayStaffSubMenu />}
                {newEventsTableAvailable && (
                    <>
                        <DropdownMenuSeparator />
                        <DropdownMenuCheckboxItem
                            checked={newEventsTableEnabled}
                            onCheckedChange={setNewEventsTable}
                            data-attr="new-events-table-switch"
                        >
                            New events table
                        </DropdownMenuCheckboxItem>
                        <DropdownMenuItem
                            onClick={() => openEventsTableTab(true)}
                            data-attr="new-events-table-open-new"
                            className={WRAPPING_ITEM_CLASS}
                        >
                            <IconExternal className="mt-0.5" />
                            <span className="whitespace-normal">Open this page with new events table</span>
                        </DropdownMenuItem>
                        <DropdownMenuItem
                            onClick={() => openEventsTableTab(false)}
                            data-attr="new-events-table-open-classic"
                            className={WRAPPING_ITEM_CLASS}
                        >
                            <IconExternal className="mt-0.5" />
                            <span className="whitespace-normal">Open this page with classic events table</span>
                        </DropdownMenuItem>
                    </>
                )}
                <DropdownMenuSeparator />
                <DropdownMenuItem onClick={() => logout()} data-attr="new-account-menu-logout-button">
                    <IconLeave />
                    Log out
                </DropdownMenuItem>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
