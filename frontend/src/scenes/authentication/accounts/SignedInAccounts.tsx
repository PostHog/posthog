import { useActions, useValues } from 'kea'

import { signedInAccountsLogic } from 'lib/components/Account/signedInAccountsLogic'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { AuthCardTitle } from 'scenes/authentication/shared/authScene/AuthCardTitle'
import { AuthSceneCard } from 'scenes/authentication/shared/authScene/AuthScene'
import { userLogic } from 'scenes/userLogic'

import { SignedInAccountList } from './SignedInAccountList'

export function SignedInAccounts(): JSX.Element {
    const { accounts, accountLimitReason, switchingAccountId, addAccountLoading, removingAccountId } =
        useValues(signedInAccountsLogic)
    const { switchAccount, addAccount, removeAccount } = useActions(signedInAccountsLogic)
    const { logout } = useActions(userLogic)
    const signedOut = accounts.some((account) => account.requires_sign_in)

    return (
        <AuthSceneCard showPendingConnection>
            <AuthCardTitle
                title="Choose an account"
                sub={
                    signedOut
                        ? 'Sign in to one of these accounts to switch between them again.'
                        : 'These accounts are signed in on this browser.'
                }
            />
            <SignedInAccountList
                accounts={accounts}
                onChoose={(account) => switchAccount(account)}
                chosenAccountId={switchingAccountId}
                accountDataAttr={() => 'signed-in-account'}
                onRemove={removeAccount}
                removingAccountId={removingAccountId}
                addLabel="Add another account"
                onAdd={() => addAccount()}
                addLoading={addAccountLoading}
                addDisabledReason={accountLimitReason}
                addDataAttr="add-signed-in-account"
            />
            <LemonButton
                className="mt-4"
                center
                fullWidth
                disabledReason={
                    switchingAccountId || addAccountLoading || removingAccountId ? 'Changing accounts' : undefined
                }
                onClick={() => logout(false, undefined, undefined, true)}
                data-attr="log-out-of-all-accounts"
            >
                Log out of all accounts
            </LemonButton>
        </AuthSceneCard>
    )
}
