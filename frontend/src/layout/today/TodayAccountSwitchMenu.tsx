import { Menu } from '@base-ui/react/menu'
import { useActions, useValues } from 'kea'

import { IconPlus, IconSort } from '@posthog/icons'
import {
    Button,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuSeparator,
    DropdownMenuSub,
    DropdownMenuSubContent,
} from '@posthog/quill'

import { signedInAccountsLogic } from 'lib/components/Account/signedInAccountsLogic'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture/ProfilePicture'
import { urls } from 'scenes/urls'

/** The button beside the current account: a list of the other signed-in accounts, or a + to add one. */
export function TodayAccountSwitchMenu(): JSX.Element | null {
    const accountSwitchingEnabled = useFeatureFlag('ACCOUNT_SWITCHING')
    const { otherAccounts, accountLimitReason } = useValues(signedInAccountsLogic)
    const { switchAccount, addAccount } = useActions(signedInAccountsLogic)

    return otherAccounts.length > 0 ? (
        <DropdownMenuSub>
            <Menu.SubmenuTrigger
                openOnHover={false}
                aria-label="Switch account"
                title="Switch account"
                data-attr="today-rail-switch-account"
                render={<Button size="icon-sm" />}
            >
                <IconSort />
            </Menu.SubmenuTrigger>
            <DropdownMenuSubContent className="w-64">
                <DropdownMenuGroup>
                    <DropdownMenuLabel>Switch to</DropdownMenuLabel>
                    {otherAccounts.map((account) => (
                        <DropdownMenuItem
                            key={account.id}
                            onClick={() => switchAccount(account, urls.default())}
                            className="h-auto py-1.5 ph-no-capture"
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
                </DropdownMenuGroup>
                {accountSwitchingEnabled && (
                    <>
                        <DropdownMenuSeparator />
                        <DropdownMenuItem
                            onClick={() => addAccount()}
                            disabled={!!accountLimitReason}
                            description={accountLimitReason ? 'Log out of an account to add another' : undefined}
                            data-attr="new-account-menu-add-account-button"
                        >
                            <IconPlus />
                            Add another account
                        </DropdownMenuItem>
                    </>
                )}
            </DropdownMenuSubContent>
        </DropdownMenuSub>
    ) : accountSwitchingEnabled ? (
        <DropdownMenuItem
            onClick={() => addAccount()}
            aria-label="Add another account"
            tooltip="Add another account"
            render={<Button size="icon-sm" />}
            data-attr="new-account-menu-add-account-button"
        >
            <IconPlus />
        </DropdownMenuItem>
    ) : null
}
