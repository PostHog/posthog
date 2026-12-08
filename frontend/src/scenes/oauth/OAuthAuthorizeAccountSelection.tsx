import { useActions, useValues } from 'kea'

import { signedInAccountsLogic } from 'lib/components/Account/signedInAccountsLogic'
import { SignedInAccountList } from 'scenes/authentication/accounts/SignedInAccountList'
import { AuthCardTitle } from 'scenes/authentication/shared/authScene/AuthCardTitle'

import { oauthAuthorizeLogic } from './oauthAuthorizeLogic'

export function OAuthAuthorizeAccountSelection(): JSX.Element {
    const { appName, accountChoice, chooserAccounts, differentAccountSignsOut } = useValues(oauthAuthorizeLogic)
    const { chooseAccount } = useActions(oauthAuthorizeLogic)
    const { switchingAccountId } = useValues(signedInAccountsLogic)
    const currentAccountId = chooserAccounts.find((account) => account.is_current)?.id ?? null

    return (
        <>
            <AuthCardTitle
                title="Choose an account"
                sub={`Pick the PostHog account to use with ${appName}.`}
                className="shrink-0 mb-3"
            />
            <div className="AuthScene__card flex flex-col gap-3 p-4 sm:p-6">
                <SignedInAccountList
                    accounts={chooserAccounts}
                    onChoose={(account) =>
                        account.is_current
                            ? chooseAccount('current_account')
                            : chooseAccount('signed_in_account', account)
                    }
                    chosenAccountId={
                        switchingAccountId ?? (accountChoice === 'current_account' ? currentAccountId : null)
                    }
                    accountDataAttr={(account) =>
                        account.is_current
                            ? 'oauth-account-selection-continue'
                            : 'oauth-account-selection-signed-in-account'
                    }
                    addLabel="Use a different account"
                    onAdd={() => chooseAccount('different_account')}
                    addLoading={accountChoice === 'different_account'}
                    addDisabledReason={null}
                    addDataAttr="oauth-account-selection-different-account"
                />
                {differentAccountSignsOut && (
                    <p className="m-0 text-xs text-muted text-pretty">
                        Using a different account signs you out of PostHog in this browser.
                    </p>
                )}
            </div>
        </>
    )
}
