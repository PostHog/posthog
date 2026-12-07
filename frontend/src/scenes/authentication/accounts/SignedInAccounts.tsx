import { useActions, useValues } from 'kea'

import { IconPlus } from '@posthog/icons'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonTag } from 'lib/lemon-ui/LemonTag'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture/ProfilePicture'
import { AuthCardTitle } from 'scenes/authentication/shared/authScene/AuthCardTitle'
import { AuthSceneCard } from 'scenes/authentication/shared/authScene/AuthScene'
import { userLogic } from 'scenes/userLogic'

import { signedInAccountsLogic } from './signedInAccountsLogic'

export function SignedInAccounts(): JSX.Element {
    const { accounts, canAddAccount, signedInAccounts, switchingAccountId, addAccountLoading } =
        useValues(signedInAccountsLogic)
    const { switchAccount, addAccount } = useActions(signedInAccountsLogic)
    const { logout } = useActions(userLogic)

    const busyReason = switchingAccountId || addAccountLoading ? 'Changing accounts' : undefined

    return (
        <AuthSceneCard showPendingConnection>
            <AuthCardTitle title="Choose an account" sub="These accounts are signed in on this browser." />
            <ul className="flex flex-col gap-2.5 m-0 p-0 list-none">
                {accounts.map((account) => {
                    const name = [account.first_name, account.last_name].filter(Boolean).join(' ')

                    return (
                        <li key={account.id}>
                            <LemonButton
                                type="secondary"
                                size="large"
                                fullWidth
                                icon={<ProfilePicture user={account} size="md" />}
                                sideIcon={account.is_current ? <LemonTag type="success">Current</LemonTag> : null}
                                loading={switchingAccountId === account.id}
                                disabledReason={switchingAccountId === account.id ? undefined : busyReason}
                                onClick={() => switchAccount(account)}
                                data-attr="signed-in-account"
                            >
                                <span className="flex flex-col min-w-0 text-left">
                                    <span className="font-semibold truncate">{name || account.email}</span>
                                    {name && <span className="text-xs text-secondary truncate">{account.email}</span>}
                                </span>
                            </LemonButton>
                        </li>
                    )
                })}
            </ul>
            <div className="flex flex-col gap-2.5 mt-5">
                <LemonButton
                    type="secondary"
                    size="large"
                    center
                    fullWidth
                    icon={<IconPlus />}
                    loading={addAccountLoading}
                    disabledReason={
                        busyReason ??
                        (canAddAccount
                            ? undefined
                            : `You can sign in to ${signedInAccounts?.max_accounts} accounts at a time on one browser. Log out of one of them first.`)
                    }
                    onClick={() => addAccount()}
                    data-attr="add-signed-in-account"
                >
                    Add another account
                </LemonButton>
                <LemonButton
                    size="large"
                    center
                    fullWidth
                    disabledReason={busyReason}
                    onClick={() => logout(false, undefined, undefined, true)}
                    data-attr="log-out-of-all-accounts"
                >
                    Log out of all accounts
                </LemonButton>
            </div>
        </AuthSceneCard>
    )
}
