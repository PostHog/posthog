import './Seekbar.scss'

import { useActions, useValues } from 'kea'
import { useEffect, useRef } from 'react'
import React from 'react'

import { Tooltip as QuillTooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'
import { SourceLoadingState } from '@posthog/replay-shared'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { useFloatingContainer } from 'lib/hooks/useFloatingContainerContext'
import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { cn } from 'lib/utils/css-classes'
import { humanFriendlyDuration } from 'lib/utils/durations'

import { ObservationSeekbarMarks } from 'products/replay_vision/frontend/components/ObservationSeekbarMarks'

import { playerInspectorLogic } from '../inspector/playerInspectorLogic'
import { playerSettingsLogic } from '../playerSettingsLogic'
import { sessionRecordingDataCoordinatorLogic } from '../sessionRecordingDataCoordinatorLogic'
import { sessionRecordingPlayerLogic } from '../sessionRecordingPlayerLogic'
import { PlayerSeekbarPreview } from './PlayerSeekbarPreview'
import { PlayerSeekbarTicks } from './PlayerSeekbarTicks'
import { seekbarLogic } from './seekbarLogic'

const SeekbarSources = React.memo(function SeekbarSourcesRaw({
    sourceLoadingStates,
    recordingStartMs,
    recordingEndMs,
}: {
    sourceLoadingStates: SourceLoadingState[]
    recordingStartMs: number
    recordingEndMs: number
}): JSX.Element | null {
    if (!sourceLoadingStates.length) {
        return null
    }

    const items: JSX.Element[] = []
    let cursor = recordingStartMs

    for (let i = 0; i < sourceLoadingStates.length; i++) {
        const s = sourceLoadingStates[i]
        const loaded = s.state === 'loaded'
        // Gap before this source — inherits this source's state
        if (s.startMs > cursor) {
            items.push(
                <div
                    key={`gap-${i}`}
                    className={cn('PlayerSeekbar__sources__item', loaded && 'PlayerSeekbar__sources__item--loaded')}
                    style={{ flex: `${s.startMs - cursor} 0 0px` }} // eslint-disable-line react/forbid-dom-props
                />
            )
        }
        items.push(
            <div
                key={i}
                className={cn('PlayerSeekbar__sources__item', loaded && 'PlayerSeekbar__sources__item--loaded')}
                // eslint-disable-next-line react/forbid-dom-props
                style={{ flex: `${s.endMs - s.startMs} 0 0px` }}
            />
        )
        cursor = s.endMs
    }

    // Gap after last source — inherits last source's state
    if (cursor < recordingEndMs) {
        const lastLoaded = sourceLoadingStates[sourceLoadingStates.length - 1].state === 'loaded'
        items.push(
            <div
                key="gap-end"
                className={cn('PlayerSeekbar__sources__item', lastLoaded && 'PlayerSeekbar__sources__item--loaded')}
                style={{ flex: `${recordingEndMs - cursor} 0 0px` }} // eslint-disable-line react/forbid-dom-props
            />
        )
    }

    return <div className="PlayerSeekbar__sources">{items}</div>
})

function UnplayableSpan({
    quill,
    reason,
    style,
}: {
    quill: boolean
    reason: string
    style: React.CSSProperties
}): JSX.Element {
    const floatingContainer = useFloatingContainer()
    // eslint-disable-next-line react/forbid-dom-props
    const span = <div className="PlayerSeekbar__unplayable" style={style} />
    return quill ? (
        <QuillTooltip>
            <TooltipTrigger render={span} />
            <TooltipContent container={floatingContainer ?? undefined}>{reason}</TooltipContent>
        </QuillTooltip>
    ) : (
        <Tooltip title={reason} placement="top">
            {span}
        </Tooltip>
    )
}

export function Seekbar({ quill = false }: { quill?: boolean }): JSX.Element {
    const {
        sessionRecordingId,
        logicProps,
        hasSnapshots,
        hasLateFullSnapshot,
        leadingUnplayableMs,
        hasUnrenderableWindow,
        unrenderableWindowSpans,
    } = useValues(sessionRecordingPlayerLogic)
    const { seekToTime } = useActions(sessionRecordingPlayerLogic)
    const { seekbarItems } = useValues(playerInspectorLogic(logicProps))
    const { endTimeMs, thumbLeftPos, isScrubbing } = useValues(seekbarLogic(logicProps))
    const { timestampFormat } = useValues(playerSettingsLogic)

    const { handleDown, setSlider, setThumb } = useActions(seekbarLogic(logicProps))
    const { sessionPlayerData, sessionPlayerMetaData, effectiveSourceLoadingStates } = useValues(
        sessionRecordingDataCoordinatorLogic(logicProps)
    )

    const sliderRef = useRef<HTMLDivElement | null>(null)
    const thumbRef = useRef<HTMLDivElement | null>(null)
    const seekBarRef = useRef<HTMLDivElement | null>(null)

    // Workaround: Something with component and logic mount timing that causes slider and thumb
    // reducers to be undefined.
    useEffect(() => {
        if (sliderRef.current && thumbRef.current) {
            setSlider(sliderRef)
            setThumb(thumbRef)
        }
    }, [sliderRef.current, thumbRef.current, sessionRecordingId]) // oxlint-disable-line react-hooks/exhaustive-deps

    const allowPreviewScrubbing = useFeatureFlag('SEEKBAR_PREVIEW_SCRUBBING')

    const recordingStartMs = sessionPlayerData.start?.valueOf() ?? 0

    return (
        <div className="flex flex-col items-end mx-4 mt-2 h-8" data-attr="rrweb-controller">
            <PlayerSeekbarTicks
                seekbarItems={seekbarItems}
                endTimeMs={endTimeMs}
                seekToTime={seekToTime}
                quill={quill}
            />

            <div
                className={cn('PlayerSeekbar', {
                    'PlayerSeekbar--scrubbing': isScrubbing,
                })}
                ref={seekBarRef}
            >
                <div
                    className="PlayerSeekbar__slider ph-no-rageclick"
                    ref={sliderRef}
                    onMouseDown={handleDown}
                    onTouchStart={handleDown}
                >
                    <SeekbarSources
                        sourceLoadingStates={effectiveSourceLoadingStates}
                        recordingStartMs={recordingStartMs}
                        recordingEndMs={sessionPlayerData.end?.valueOf() ?? 0}
                    />
                    <ObservationSeekbarMarks endTimeMs={endTimeMs} onSeek={seekToTime} />
                    {hasLateFullSnapshot && endTimeMs > 0 ? (
                        <UnplayableSpan
                            quill={quill}
                            reason={`The first ${humanFriendlyDuration(leadingUnplayableMs / 1000, {
                                maxUnits: 2,
                            })} can't be played. The first screen snapshot arrived late.`}
                            style={{ width: `${Math.min(100, (leadingUnplayableMs / endTimeMs) * 100)}%` }}
                        />
                    ) : null}
                    {hasUnrenderableWindow && endTimeMs > 0
                        ? unrenderableWindowSpans.map((span) => (
                              <UnplayableSpan
                                  key={span.startTimestamp}
                                  quill={quill}
                                  reason={`${humanFriendlyDuration((span.endTimestamp - span.startTimestamp) / 1000, {
                                      maxUnits: 2,
                                  })} can't be played. A browser window opened without sending a screen snapshot.`}
                                  style={{
                                      left: `${Math.min(
                                          100,
                                          ((span.startTimestamp - recordingStartMs) / endTimeMs) * 100
                                      )}%`,
                                      width: `${Math.min(
                                          100,
                                          ((span.endTimestamp - span.startTimestamp) / endTimeMs) * 100
                                      )}%`,
                                  }}
                              />
                          ))
                        : null}
                    <div
                        className="PlayerSeekbar__played"
                        // eslint-disable-next-line react/forbid-dom-props
                        style={{ width: `${Math.max(thumbLeftPos, 0)}px` }}
                    />

                    <div
                        className="PlayerSeekbar__thumb"
                        ref={thumbRef}
                        // eslint-disable-next-line react/forbid-dom-props
                        style={{ transform: `translateX(${thumbLeftPos}px)` }}
                    />

                    {hasSnapshots ? (
                        <PlayerSeekbarPreview
                            minMs={0}
                            maxMs={sessionPlayerData.durationMs}
                            seekBarRef={seekBarRef}
                            activeMs={
                                sessionPlayerMetaData?.active_seconds
                                    ? sessionPlayerMetaData.active_seconds * 1000
                                    : null
                            }
                            timestampFormat={timestampFormat}
                            startTime={sessionPlayerData.start}
                            showPreviewFrame={!!allowPreviewScrubbing}
                        />
                    ) : null}
                </div>
            </div>
        </div>
    )
}
