import { Menu } from '@base-ui/react/menu'
import { useActions, useValues } from 'kea'

import { IconPlus, IconSort } from '@posthog/icons'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture/ProfilePicture'
import { ButtonPrimitive } from 'lib/ui/Button/ButtonPrimitives'
import { DropdownMenuSeparator } from 'lib/ui/DropdownMenu/DropdownMenu'
import { Label } from 'lib/ui/Label/Label'
import { urls } from 'scenes/urls'

import { signedInAccountsLogic } from './signedInAccountsLogic'

/** The button beside the current account: a list of the other signed-in accounts, or a + to add one. */
export function NewAccountMenuAccountSwitch(): JSX.Element | null {
    const accountSwitchingEnabled = useFeatureFlag('ACCOUNT_SWITCHING')
    const { otherAccounts, accountLimitReason } = useValues(signedInAccountsLogic)
    const { switchAccount, addAccount } = useActions(signedInAccountsLogic)

    return otherAccounts.length > 0 ? (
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
                                        <ProfilePicture user={account} size="xs" />
                                        <span className="flex flex-col truncate">
                                            <span className="truncate">{account.first_name || account.email}</span>
                                            {account.first_name && (
                                                <span className="text-tertiary text-xs truncate">{account.email}</span>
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
                                                accountLimitReason ? { [accountLimitReason]: true } : undefined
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
    ) : accountSwitchingEnabled ? (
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
    ) : null
}
