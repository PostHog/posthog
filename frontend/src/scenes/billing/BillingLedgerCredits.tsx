import { useId, useState } from 'react'

import { IconChevronDown, IconChevronRight, IconInfo } from '@posthog/icons'
import { LemonButton, LemonTable, LemonTableColumns, Tooltip } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'
import { cn } from 'lib/utils/css-classes'
import { humanFriendlyCurrency } from 'lib/utils/numbers'
import { capitalizeFirstLetter } from 'lib/utils/strings'

import { LedgerCreditBalance, LedgerCreditPool } from '~/types'

const amountWidth = 'w-30 @lg:w-36'

function ProductScope({ pool }: { pool: LedgerCreditPool }): JSX.Element {
    const { eligibility_label: label, restriction } = pool
    if (!restriction) {
        return <span>{label ?? 'All products'}</span>
    }

    const excluded = restriction.kind === 'exclude'
    const names = restriction.products.map((product) => product.name).join(', ')
    const detail = `${excluded ? 'All except ' : ''}${names}`
    if (!label || label === detail) {
        return <span className="break-words">{label ?? detail}</span>
    }

    return (
        <Tooltip
            openOnClick
            placement="bottom-start"
            title={
                <div>
                    <div className="font-semibold mb-1">{excluded ? 'Excluded products' : 'Included products'}</div>
                    <ul className="m-0 list-disc pl-4">
                        {restriction.products.map((product) => (
                            <li key={product.key}>{product.name}</li>
                        ))}
                    </ul>
                </div>
            }
        >
            <LemonButton size="xsmall" noPadding aria-label={`${label}: ${detail}`} className="!font-normal">
                <span className="text-secondary underline decoration-dotted underline-offset-3">{label}</span>
            </LemonButton>
        </Tooltip>
    )
}

const columns: LemonTableColumns<LedgerCreditPool> = [
    {
        title: 'Credit',
        key: 'credit',
        className: 'pl-2!',
        render: (_, pool) => (
            <div className="flex flex-col gap-0.5 py-1.5">
                <span className="font-semibold text-primary">{capitalizeFirstLetter(pool.category)}</span>
                <div className="flex flex-col items-start gap-x-2 gap-y-0.5 text-xs text-secondary @2xl:flex-row @2xl:items-baseline">
                    <span className="whitespace-nowrap">
                        {pool.expires_on
                            ? `Expires ${dayjs.utc(pool.expires_on).format('MMM D, YYYY')}${
                                  pool.expiry_rule === 'startup_period' ? '*' : ''
                              } (UTC)`
                            : 'No expiry'}
                    </span>
                    <span aria-hidden className="hidden text-muted @2xl:inline">
                        ·
                    </span>
                    <ProductScope pool={pool} />
                </div>
            </div>
        ),
    },
    ...(['available', 'pending'] as const).map((key): LemonTableColumns<LedgerCreditPool>[number] => ({
        title: key === 'available' ? 'Available' : 'Being applied',
        key,
        align: 'right',
        className: amountWidth,
        render: (_, pool) => (
            <span
                className={cn(
                    'whitespace-nowrap tabular-nums',
                    Number(pool[key]) === 0 ? 'text-muted' : 'font-medium text-primary'
                )}
            >
                {humanFriendlyCurrency(pool[key])}
            </span>
        ),
    })),
]

function CreditTotal({
    amount,
    label,
    help,
    primary,
}: {
    amount: string
    label: string
    help: string
    primary?: boolean
}): JSX.Element {
    return (
        <div
            className={cn(
                amountWidth,
                'shrink-0 min-w-max flex flex-col items-end gap-0.5 pl-2',
                primary ? 'pr-2' : 'pr-4'
            )}
        >
            <span className="inline-flex items-center gap-1 whitespace-nowrap text-xs text-secondary">
                <span>{label}</span>
                <Tooltip title={help} placement="top" openOnClick>
                    <LemonButton
                        noPadding
                        size="xsmall"
                        aria-label={`About ${label.toLowerCase()}`}
                        icon={<IconInfo className="text-base text-secondary" />}
                    />
                </Tooltip>
            </span>
            <span
                className={cn(
                    'whitespace-nowrap text-xl leading-6 tabular-nums',
                    primary ? 'font-bold' : 'font-semibold text-secondary'
                )}
            >
                {humanFriendlyCurrency(amount)}
            </span>
        </div>
    )
}

export function BillingLedgerCredits({ credits }: { credits: LedgerCreditBalance }): JSX.Element | null {
    const [expanded, setExpanded] = useState(false)
    const detailsId = useId()

    if (!credits.pools.length) {
        return null
    }

    return (
        <section
            aria-label="Credits"
            className="@container max-w-300 mt-6 w-full rounded border border-primary bg-surface-primary"
            data-attr="billing-credits-section"
        >
            <div className="flex items-center justify-between gap-2 px-4 py-3.5">
                <h3 className="mb-0">
                    <LemonButton
                        size="small"
                        noPadding
                        className="aria-expanded:not-hover:not-focus-visible:bg-transparent! px-2"
                        sideIcon={
                            expanded ? (
                                <IconChevronDown className="size-4 text-secondary" />
                            ) : (
                                <IconChevronRight className="size-4 text-secondary" />
                            )
                        }
                        aria-label={expanded ? 'Hide credit details' : 'Show credit details'}
                        aria-expanded={expanded}
                        aria-controls={detailsId}
                        data-attr="billing-credit-details-toggle"
                        onClick={() => setExpanded(!expanded)}
                    >
                        <span className="text-base font-semibold">Credits</span>
                    </LemonButton>
                </h3>
                <div className="flex">
                    <CreditTotal
                        amount={credits.available}
                        label="Available credits"
                        help="Credit you can use on upcoming invoices."
                        primary
                    />
                    <CreditTotal
                        amount={credits.pending}
                        label="Being applied"
                        help="Credit set aside to be applied to invoices."
                    />
                </div>
            </div>
            <div id={detailsId} hidden={!expanded} className="border-t border-primary px-4 pb-3 pt-1">
                {expanded && (
                    <>
                        <LemonTable
                            dataSource={credits.pools}
                            columns={columns}
                            rowKey="id"
                            embedded
                            stealth
                            size="small"
                            uppercaseHeader={false}
                        />
                        {credits.pools.some((pool) => pool.expires_on && pool.expiry_rule === 'startup_period') && (
                            <p className="mx-2 mb-0 mt-2 border-t border-primary pt-2 text-xs text-secondary">
                                * Startup credits stay available until your first billing period that starts after this
                                date.
                            </p>
                        )}
                    </>
                )}
            </div>
        </section>
    )
}
