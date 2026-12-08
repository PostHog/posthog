import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { IconClock } from '@posthog/icons'
import { LemonButton, LemonButtonProps, Tooltip } from '@posthog/lemon-ui'

import { Dayjs, dayjs } from 'lib/dayjs'
import { useKeyHeld } from 'lib/hooks/useKeyHeld'
import { IconSkipBackward } from 'lib/lemon-ui/icons'
import { KeyboardShortcut } from 'lib/lemon-ui/KeyboardShortcut/KeyboardShortcut'
import { cn } from 'lib/utils/css-classes'
import { formatLocalizedDate, formatLocalizedTime } from 'lib/utils/datetime'
import { colonDelimitedDuration } from 'lib/utils/durations'
import { capitalizeFirstLetter } from 'lib/utils/strings'
import { shortTimeZone } from 'lib/utils/timezones'
import { SimpleTimeLabel } from 'scenes/session-recordings/components/SimpleTimeLabel'
import {
    ONE_SECOND_MS,
    sessionRecordingPlayerLogic,
} from 'scenes/session-recordings/player/sessionRecordingPlayerLogic'
import { QuillPlayerBarButton } from 'scenes/session-recordings/player/watch/QuillPlayerBarButton'

import { HotKeyOrModifier } from '~/types'

import { TimestampFormat, playerSettingsLogic } from '../playerSettingsLogic'
import { seekbarLogic } from './seekbarLogic'

const TIMESTAMP_FORMAT_LABELS: Record<TimestampFormat, string> = {
    [TimestampFormat.Relative]: 'Relative',
    [TimestampFormat.UTC]: 'UTC',
    [TimestampFormat.Device]: 'Device',
}

function formatTimestampForTooltip(timestamp: number | undefined, format: TimestampFormat): string {
    if (timestamp === undefined) {
        return '--:--:--'
    }
    const d = format === TimestampFormat.UTC ? dayjs(timestamp).tz('UTC') : dayjs(timestamp)
    const formatted = d.format(`${formatLocalizedDate()}, ${formatLocalizedTime()}`)
    const timezone = format === TimestampFormat.UTC ? 'UTC' : shortTimeZone(undefined, d.toDate())
    return `${formatted} ${timezone}`
}

function RelativeTimestampLabel({ size }: { size: 'small' | 'normal' }): JSX.Element {
    const { logicProps, currentPlayerTimeSeconds, sessionPlayerData } = useValues(sessionRecordingPlayerLogic)
    const { isScrubbing, scrubbingTimeSeconds } = useValues(seekbarLogic(logicProps))

    const startTimeSeconds = (isScrubbing ? scrubbingTimeSeconds : currentPlayerTimeSeconds) ?? 0
    const endTimeSeconds = Math.floor(sessionPlayerData.durationMs / 1000)

    const fixedUnits = endTimeSeconds > 3600 ? 3 : 2

    const current = colonDelimitedDuration(startTimeSeconds, fixedUnits)
    const total = colonDelimitedDuration(endTimeSeconds, fixedUnits)
    const fullDisplay = (
        <div className="flex gap-0.5">
            <span>{current}</span>
            <span>/</span>
            <span>{total}</span>
        </div>
    )
    return size === 'small' ? (
        <span className="text-muted text-xs">{current}</span>
    ) : (
        <span className="text-muted text-xs">{fullDisplay}</span>
    )
}

export function Timestamp({
    size,
    noPadding,
    fixedTimestamp,
    hideIcon,
    quill = false,
}: {
    size: 'small' | 'normal'
    fixedTimestamp?: string | number | Dayjs | null
    hideIcon?: boolean
    quill?: boolean
} & Pick<LemonButtonProps, 'noPadding'>): JSX.Element {
    const { logicProps, currentTimestamp, currentPlayerTimeSeconds, sessionPlayerData } =
        useValues(sessionRecordingPlayerLogic)
    const { isScrubbing, scrubbingTime, scrubbingTimeSeconds } = useValues(seekbarLogic(logicProps))
    const { timestampFormat } = useValues(playerSettingsLogic)
    const { setTimestampFormat } = useActions(playerSettingsLogic)
    const [isHovered, setIsHovered] = useState(false)

    const isFixed = fixedTimestamp != null
    const fixedMs = isFixed ? dayjs(fixedTimestamp).valueOf() : undefined

    const scrubbingTimestamp = sessionPlayerData.start?.valueOf()
        ? scrubbingTime + sessionPlayerData.start?.valueOf()
        : undefined

    const activeTimestamp = isFixed ? fixedMs : isScrubbing ? scrubbingTimestamp : currentTimestamp
    const relativeTimeSeconds = (isScrubbing ? scrubbingTimeSeconds : currentPlayerTimeSeconds) ?? 0
    const relativeTime = colonDelimitedDuration(relativeTimeSeconds, 2)

    // Relative format has no meaning for a fixed point in time, so clicks only cycle UTC and Device.
    const availableFormats = isFixed ? [TimestampFormat.UTC, TimestampFormat.Device] : Object.values(TimestampFormat)
    const displayFormat =
        isFixed && timestampFormat === TimestampFormat.Relative ? TimestampFormat.UTC : timestampFormat
    const nextIndex = (availableFormats.indexOf(displayFormat) + 1) % availableFormats.length
    const nextFormat = availableFormats[nextIndex]

    const tooltipContent = (
        <div className="space-y-1">
            {availableFormats.map((format) => {
                const isCurrent = format === displayFormat
                const label = TIMESTAMP_FORMAT_LABELS[format]
                const value =
                    format === TimestampFormat.Relative
                        ? relativeTime
                        : formatTimestampForTooltip(activeTimestamp, format)

                return (
                    <div
                        key={format}
                        className={cn(
                            'flex justify-between gap-4 px-1 -mx-1 rounded',
                            isCurrent && (quill ? 'bg-current/20' : 'bg-white/20')
                        )}
                    >
                        <span>{label}</span>
                        <span className="font-mono text-right">{value}</span>
                    </div>
                )
            })}
            <div
                className={cn('opacity-75 text-xs border-t pt-1 mt-1', quill ? 'border-current/20' : 'border-white/20')}
            >
                Click to show time in {TIMESTAMP_FORMAT_LABELS[nextFormat].toLowerCase()} format
            </div>
        </div>
    )

    const timeLabel = (
        <span className="font-mono">
            {displayFormat === TimestampFormat.Relative ? (
                <RelativeTimestampLabel size={size} />
            ) : (
                <SimpleTimeLabel startTime={activeTimestamp} timestampFormat={displayFormat} containerSize={size} />
            )}
        </span>
    )

    if (quill) {
        return (
            <QuillPlayerBarButton
                size="sm"
                data-attr="recording-timestamp"
                tooltip={tooltipContent}
                closeTooltipOnClick={false}
                onClick={() => setTimestampFormat(nextFormat)}
            >
                {hideIcon ? null : <IconClock />}
                {timeLabel}
            </QuillPlayerBarButton>
        )
    }

    return (
        <Tooltip title={tooltipContent} placement="top" visible={isHovered}>
            <LemonButton
                data-attr="recording-timestamp"
                className="text-center whitespace-nowrap text-xs"
                noPadding={noPadding}
                size="xsmall"
                icon={hideIcon ? undefined : <IconClock className="text-muted" />}
                onMouseEnter={() => setIsHovered(true)}
                onMouseLeave={() => setIsHovered(false)}
                onClick={() => {
                    setTimestampFormat(nextFormat)
                }}
            >
                {timeLabel}
            </LemonButton>
        </Tooltip>
    )
}

export function SeekSkip({
    direction,
    quill = false,
}: {
    direction: 'forward' | 'backward'
    quill?: boolean
}): JSX.Element {
    const { seekForward, seekBackward } = useActions(sessionRecordingPlayerLogic)
    const { jumpTimeMs } = useValues(sessionRecordingPlayerLogic)

    const altKeyHeld = useKeyHeld('Alt')
    const jumpTimeSeconds = altKeyHeld ? 1 : jumpTimeMs / 1000

    const arrowKey: Partial<Record<HotKeyOrModifier, true>> = {}
    if (direction === 'forward') {
        arrowKey.arrowright = true
    }
    if (direction === 'backward') {
        arrowKey.arrowleft = true
    }

    const seek = (): void => {
        const amount = altKeyHeld ? ONE_SECOND_MS : undefined
        if (direction === 'forward') {
            seekForward(amount)
        } else {
            seekBackward(amount)
        }
    }
    const icon = (
        <div className="PlayerControlSeekIcon">
            <span className="PlayerControlSeekIcon__seconds">{jumpTimeSeconds}</span>
            <IconSkipBackward
                className={cn('PlayerControlSeekIcon__icon', quill ? 'size-5' : 'text-2xl', {
                    'PlayerControlSeekIcon__icon--forward': direction === 'forward',
                })}
            />
        </div>
    )

    if (quill) {
        return (
            <QuillPlayerBarButton
                data-attr={`seek-skip-${direction}`}
                aria-label={`${capitalizeFirstLetter(direction)} ${jumpTimeSeconds}s`}
                tooltip={
                    <span className="flex flex-col gap-1">
                        {!altKeyHeld ? (
                            <span className="flex items-center gap-1">
                                {capitalizeFirstLetter(direction)} {jumpTimeSeconds}s <KeyboardShortcut {...arrowKey} />
                            </span>
                        ) : null}
                        <span className="flex items-center gap-1">
                            {capitalizeFirstLetter(direction)} 1s <KeyboardShortcut option {...arrowKey} />
                        </span>
                    </span>
                }
                onClick={seek}
                className="ph-no-rageclick"
            >
                {icon}
            </QuillPlayerBarButton>
        )
    }

    return (
        <Tooltip
            placement="top"
            delayMs={100}
            title={
                <div className="text-center">
                    {!altKeyHeld ? (
                        <>
                            {capitalizeFirstLetter(direction)} {jumpTimeSeconds}s <KeyboardShortcut {...arrowKey} />
                            <br />
                        </>
                    ) : null}
                    {capitalizeFirstLetter(direction)} 1s <KeyboardShortcut option {...arrowKey} />
                </div>
            }
        >
            <LemonButton
                data-attr={`seek-skip-${direction}`}
                size="xsmall"
                noPadding={true}
                onClick={seek}
                className="ph-no-rageclick"
            >
                {icon}
            </LemonButton>
        </Tooltip>
    )
}
