import { IconPlus, IconX } from '@posthog/icons'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonTag } from 'lib/lemon-ui/LemonTag'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture/ProfilePicture'

import type { SignedInAccountApi } from '~/generated/core/api.schemas'

export interface SignedInAccountListProps {
    accounts: SignedInAccountApi[]
    onChoose: (account: SignedInAccountApi) => void
    /** The account whose choice is in flight. Every other row waits. */
    chosenAccountId: string | null
    accountDataAttr: (account: SignedInAccountApi) => string
    /** Shows a log out button on each row when set. */
    onRemove?: (account: SignedInAccountApi) => void
    removingAccountId?: string | null
    addLabel: string
    onAdd: () => void
    addLoading: boolean
    addDisabledReason: string | null
    addDataAttr: string
}

export function SignedInAccountList({
    accounts,
    onChoose,
    chosenAccountId,
    accountDataAttr,
    onRemove,
    removingAccountId,
    addLabel,
    onAdd,
    addLoading,
    addDisabledReason,
    addDataAttr,
}: SignedInAccountListProps): JSX.Element {
    const busyReason = chosenAccountId || addLoading || removingAccountId ? 'Changing accounts' : undefined

    return (
        <ul className="flex flex-col gap-2 m-0 p-0 list-none">
            {accounts.map((account) => {
                const name = [account.first_name, account.last_name].filter(Boolean).join(' ')
                const status = account.is_current ? (
                    <LemonTag type="success">Current</LemonTag>
                ) : account.requires_sign_in ? (
                    <LemonTag type="muted">Signed out</LemonTag>
                ) : null

                return (
                    // Other people's names and emails stay out of autocapture and session replay.
                    <li key={account.id} className="ph-no-capture">
                        <LemonButton
                            type="secondary"
                            size="large"
                            fullWidth
                            // A name without an email draws initials, so the list sends no email hash to Gravatar.
                            icon={<ProfilePicture name={name || account.email.split('@')[0]} size="lg" />}
                            loading={chosenAccountId === account.id || removingAccountId === account.id}
                            disabledReason={chosenAccountId === account.id ? undefined : busyReason}
                            onClick={() => onChoose(account)}
                            data-attr={accountDataAttr(account)}
                            sideAction={
                                onRemove
                                    ? {
                                          icon: <IconX className="size-4 text-secondary" />,
                                          tooltip: 'Log out of this account',
                                          'aria-label': `Log out of ${account.email}`,
                                          onClick: () => onRemove(account),
                                          disabledReason: busyReason,
                                          'data-attr': 'remove-signed-in-account',
                                          divider: false,
                                      }
                                    : undefined
                            }
                        >
                            <span className="flex items-center gap-2 min-w-0 flex-1">
                                <span className="flex flex-col min-w-0 text-left">
                                    <span className="font-semibold truncate">{name || account.email}</span>
                                    {name && <span className="text-xs text-secondary truncate">{account.email}</span>}
                                </span>
                                {status && <span className="ml-auto shrink-0">{status}</span>}
                            </span>
                        </LemonButton>
                    </li>
                )
            })}
            <li>
                <LemonButton
                    type="secondary"
                    size="large"
                    fullWidth
                    icon={
                        <span className="flex items-center justify-center size-8 rounded-full border border-dashed border-bold text-secondary">
                            <IconPlus />
                        </span>
                    }
                    loading={addLoading}
                    disabledReason={addLoading ? undefined : (busyReason ?? addDisabledReason ?? undefined)}
                    onClick={onAdd}
                    data-attr={addDataAttr}
                >
                    <span className="font-semibold">{addLabel}</span>
                </LemonButton>
            </li>
        </ul>
    )
}
