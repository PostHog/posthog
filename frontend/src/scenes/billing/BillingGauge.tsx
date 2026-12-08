import './BillingGauge.scss'

import clsx from 'clsx'
import { useMemo } from 'react'

import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { isUsageAtOrOverLimit } from 'lib/logic/billing/usageLimits'

import { BillingProductV2AddonType, BillingProductV2Type } from '~/types'

import { createProductValueFormatter, formatDisplayUsage, hasDisplayFormatting } from './billing-utils'
import { BillingGaugeItemKind, BillingGaugeItemType } from './types'

/*
 * Billing Gauge Item: Individual bars on the billing gauge.
 */
type BillingGaugeItemProps = {
    item: BillingGaugeItemType
    maxValue: number
    isWithinUsageLimit: boolean
    isTop: boolean
    product?: BillingProductV2Type | BillingProductV2AddonType
}

const BillingGaugeItem = ({
    item,
    maxValue,
    isWithinUsageLimit,
    isTop,
    product,
}: BillingGaugeItemProps): JSX.Element => {
    const width = `${(item.value / maxValue) * 100}%`

    const formatValue = product ? createProductValueFormatter(product) : (v: number | null) => v?.toLocaleString() ?? ''
    const formattedValue = formatValue(item.value)
    const tooltipValue =
        product && hasDisplayFormatting(product) ? formatDisplayUsage(item.value, product) : item.value.toLocaleString()

    return (
        <div
            className={clsx(
                `BillingGaugeItem BillingGaugeItem--${item.type}`,
                {
                    'BillingGaugeItem--within-usage-limit': isWithinUsageLimit,
                },
                'absolute top-0 left-0 bottom-0 h-2'
            )}
            // eslint-disable-next-line react/forbid-dom-props
            style={{ '--billing-gauge-item-width': width } as React.CSSProperties}
        >
            <div className="absolute right-0 w-px h-full bg-surface-primary" />
            <Tooltip title={item.prefix ? `${item.prefix}${tooltipValue}` : tooltipValue} placement="right">
                <div
                    className={clsx('BillingGaugeItem__info', {
                        'BillingGaugeItem__info--bottom': !isTop,
                    })}
                >
                    <b>{item.text}</b>
                    <div>{item.prefix ? `${item.prefix}${formattedValue}` : formattedValue}</div>
                </div>
            </Tooltip>
        </div>
    )
}

/*
 * Billing Gauge.
 */
export type BillingGaugeProps = {
    items: BillingGaugeItemType[]
    product: BillingProductV2Type | BillingProductV2AddonType
}

export function BillingGauge({ items, product }: BillingGaugeProps): JSX.Element {
    const maxValue = useMemo(() => {
        return Math.max(100, ...items.map((item) => item.value)) * 1.3
    }, [items])
    const isWithinUsageLimit = !isUsageAtOrOverLimit(product.percentage_usage)

    const sortedItems = useMemo(() => {
        return [...items]
            .filter((item) => item.type !== BillingGaugeItemKind.IncludedUsage)
            .sort((a, b) => a.value - b.value)
    }, [items])
    const includedItem = items.find((item) => item.type === BillingGaugeItemKind.IncludedUsage)
    const currentUsage = items.find((item) => item.type === BillingGaugeItemKind.CurrentUsage)?.value ?? 0
    const includedSpan = Math.max(currentUsage, includedItem?.value ?? 0)

    return (
        <div className="relative h-2 bg-border-light my-16">
            {sortedItems.map((item, i) => (
                <BillingGaugeItem
                    key={i}
                    item={item}
                    maxValue={maxValue}
                    isWithinUsageLimit={isWithinUsageLimit}
                    isTop={i % 2 !== 0}
                    product={product}
                />
            ))}
            {includedItem && includedSpan > 0 && (
                <Tooltip title={includedItem.tooltip ?? includedItem.text}>
                    <div
                        className="absolute top-0 left-0 bottom-0 h-2 z-[1]"
                        data-attr="billing-gauge-included-usage"
                        tabIndex={0}
                        role="img"
                        aria-label={includedItem.tooltip}
                        // eslint-disable-next-line react/forbid-dom-props
                        style={{ width: `${(includedSpan / maxValue) * 100}%` }}
                    >
                        <div
                            className={`BillingGaugeItem BillingGaugeItem--${includedItem.type} absolute top-0 left-0 bottom-0 h-2`}
                            // eslint-disable-next-line react/forbid-dom-props
                            style={
                                {
                                    // Widths here are relative to the current usage bar. The floor keeps a small
                                    // share visible, and the cap keeps it inside the bar it is part of.
                                    '--billing-gauge-item-width': `min(100%, max(0.5rem, ${
                                        (includedItem.value / includedSpan) * 100
                                    }%))`,
                                } as React.CSSProperties
                            }
                        />
                    </div>
                </Tooltip>
            )}
        </div>
    )
}
