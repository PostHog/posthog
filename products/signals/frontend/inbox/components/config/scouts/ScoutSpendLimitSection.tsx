import { useState } from 'react'

import { LemonInput, LemonSelect, Link } from '@posthog/lemon-ui'

import type {
    CalendarUnitEnumApi,
    PatchedSignalScoutConfigUpdateApi as SignalScoutConfigUpdate,
    SignalScoutConfigApi as SignalScoutConfig,
} from 'products/signals/frontend/generated/api.schemas'

import { scoutDisplayName } from '../../../utils/scoutRunsWindow'
import {
    DEFAULT_SCOUT_SPEND_LIMIT_WINDOW,
    SCOUT_SPEND_LIMIT_WINDOW_OPTIONS,
    scoutSpendLimit,
    scoutSpendLimitAmountError,
    scoutSpendLimitAmountToSave,
    scoutSpendLimitUsageText,
} from '../../../utils/scoutSpendLimit'
import { ScoutSpendLimitResumeTime } from './ScoutSpendLimitResumeTime'
import { ScoutSpendLimitUsage } from './ScoutSpendLimitUsage'

/**
 * The spend limit row of the scout settings form: an amount and a window, with what the scout spent
 * against the saved limit underneath. An empty amount means no limit.
 *
 * The amount saves on blur or Enter, like the cron expression, so a half-typed amount never saves.
 * The amount and the window always save together, because the API refuses half of the pair.
 */
export function ScoutSpendLimitSection({
    config,
    onUpdate,
    updating = false,
}: {
    config: SignalScoutConfig
    onUpdate: (configId: string, updates: SignalScoutConfigUpdate) => void
    updating?: boolean
}): JSX.Element {
    const limit = scoutSpendLimit(config)
    // Undefined until something is typed, so an untouched field follows the saved limit. Once typed,
    // the amount stays put, so a refused save leaves it on screen to correct.
    const [amountDraft, setAmountDraft] = useState<number | null | undefined>(undefined)
    // A window picked before any amount is typed has nothing to save with yet.
    const [pickedWindow, setPickedWindow] = useState<CalendarUnitEnumApi | null>(null)
    const amount = amountDraft === undefined ? (limit?.limitUsd ?? null) : amountDraft
    const selectedWindow = limit?.window ?? pickedWindow ?? DEFAULT_SCOUT_SPEND_LIMIT_WINDOW
    const error = scoutSpendLimitAmountError(amount)
    const disabledReason = updating ? 'Saving scout settings' : undefined

    const save = (nextAmount: number | null, nextWindow: CalendarUnitEnumApi): void => {
        if (scoutSpendLimitAmountError(nextAmount)) {
            return
        }
        if (nextAmount === null) {
            if (limit) {
                onUpdate(config.id, { spend_limit_usd: null, spend_limit_window: null })
            }
            return
        }
        const amountToSave = scoutSpendLimitAmountToSave(nextAmount)
        if (limit && amountToSave === limit.limitUsd && nextWindow === limit.window) {
            return
        }
        onUpdate(config.id, { spend_limit_usd: amountToSave, spend_limit_window: nextWindow })
    }
    const saveAmount = (): void => {
        if (amountDraft !== undefined) {
            save(amount, selectedWindow)
        }
    }
    const removeLimit = (): void => {
        setAmountDraft(undefined)
        onUpdate(config.id, { spend_limit_usd: null, spend_limit_window: null })
    }

    return (
        <div className="flex flex-col gap-1">
            <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2">
                <div className="flex min-w-0 flex-1 basis-56 flex-col">
                    <span className="text-xs text-default">Spend limit</span>
                    <span className="text-[11.5px] text-muted">
                        The most this scout can spend in a rolling window. It is checked before each run starts and
                        never during a run, so the scout can go over it by the cost of one run. Leave the amount empty
                        for no limit.
                    </span>
                </div>
                <div className="flex shrink-0 items-center gap-1">
                    <LemonInput
                        type="number"
                        min={0.01}
                        step={0.01}
                        size="small"
                        className="w-28"
                        prefix={<span className="text-muted">$</span>}
                        // NaN renders as an empty field and keeps the input controlled.
                        value={amount ?? NaN}
                        placeholder="No limit"
                        status={error ? 'danger' : 'default'}
                        disabledReason={disabledReason}
                        // An emptied number field reports NaN, and empty means no limit.
                        onChange={(value) => setAmountDraft(value === undefined || isNaN(value) ? null : value)}
                        onBlur={saveAmount}
                        onPressEnter={saveAmount}
                        aria-label={`${scoutDisplayName(config)} spend limit amount`}
                        data-attr="scout-spend-limit-amount"
                    />
                    <LemonSelect
                        size="small"
                        value={selectedWindow}
                        options={SCOUT_SPEND_LIMIT_WINDOW_OPTIONS}
                        disabledReason={disabledReason}
                        className="w-32"
                        onChange={(value) => {
                            setPickedWindow(value)
                            if (amount !== null) {
                                save(amount, value)
                            }
                        }}
                        aria-label={`${scoutDisplayName(config)} spend limit window`}
                        data-attr="scout-spend-limit-window"
                    />
                </div>
            </div>
            {error ? (
                <span className="text-[11.5px] text-danger">{error}</span>
            ) : limit ? (
                <div className="flex flex-col gap-1 text-[11.5px] text-secondary">
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                        <ScoutSpendLimitUsage limit={limit} text={scoutSpendLimitUsageText(limit)} />
                        <Link
                            className="text-[11.5px]"
                            onClick={removeLimit}
                            disabledReason={disabledReason}
                            data-attr="scout-spend-limit-remove"
                        >
                            Remove limit
                        </Link>
                    </div>
                    {limit.reached ? (
                        <span>
                            <span>
                                Limit reached. No runs start, including Run now, until earlier spend leaves the window
                                or you raise the limit.{' '}
                            </span>
                            <ScoutSpendLimitResumeTime limit={limit} />
                            <span> The scout stays enabled.</span>
                        </span>
                    ) : null}
                </div>
            ) : (
                <span className="text-[11.5px] text-muted">
                    No limit. This scout runs on its schedule whatever it spends.
                </span>
            )}
        </div>
    )
}
