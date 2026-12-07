import { IconPlus } from '@posthog/icons'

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
    addLabel,
    onAdd,
    addLoading,
    addDisabledReason,
    addDataAttr,
}: SignedInAccountListProps): JSX.Element {
    const busyReason = chosenAccountId || addLoading ? 'Changing accounts' : undefined

    return (
        <ul className="flex flex-col gap-2 m-0 p-0 list-none">
            {accounts.map((account) => {
                const name = [account.first_name, account.last_name].filter(Boolean).join(' ')

                return (
                    <li key={account.id}>
                        <LemonButton
                            type="secondary"
                            size="large"
                            fullWidth
                            icon={<ProfilePicture user={account} size="lg" />}
                            sideIcon={account.is_current ? <LemonTag type="success">Current</LemonTag> : null}
                            loading={chosenAccountId === account.id}
                            disabledReason={chosenAccountId === account.id ? undefined : busyReason}
                            onClick={() => onChoose(account)}
                            data-attr={accountDataAttr(account)}
                        >
                            <span className="flex flex-col min-w-0 text-left">
                                <span className="font-semibold truncate">{name || account.email}</span>
                                {name && <span className="text-xs text-secondary truncate">{account.email}</span>}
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
