import clsx from 'clsx'
import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import React, { memo, useEffect, useMemo } from 'react'
import useResizeObserver from 'use-resize-observer'

import { IconComment } from '@posthog/icons'
import { Tooltip as QuillTooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { PropertyKeyInfo } from 'lib/components/PropertyKeyInfo'
import { LazyRichContentPreview, LazyTextContent } from 'lib/components/RichContentEditor/LazyRichContent'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { useFloatingContainer } from 'lib/hooks/useFloatingContainerContext'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { autoCaptureEventToDescription } from 'lib/utils/events'
import { getPrimaryPropertyForEvent } from 'lib/utils/events'
import {
    InspectorListItem,
    InspectorListItemComment,
    InspectorListItemEvent,
    InspectorListItemExperimentVariant,
    InspectorListItemMetricEvent,
    InspectorListItemNotebookComment,
} from 'scenes/session-recordings/player/inspector/playerInspectorLogic'
import { QuillUserAvatar } from 'scenes/session-recordings/player/watch/QuillUserAvatar'
import { isSingleEmoji } from 'scenes/session-recordings/utils'

import { primaryEventPropertiesModel } from '~/models/primaryEventPropertiesModel'

import { SeekbarGlyph, resolveOverlappingGlyphs } from './seekbarTickOffsets'

// keep in sync with --emoji-width / --comment-width in Seekbar.scss
const EMOJI_TICK_WIDTH_PX = 16
const COMMENT_TICK_WIDTH_PX = 12

function isEventItem(x: InspectorListItem): x is InspectorListItemEvent {
    return 'data' in x && !!x.data && 'event' in x.data
}

function isExperimentVariantItem(x: InspectorListItem): x is InspectorListItemExperimentVariant {
    return x.type === 'experiment-variant'
}

function isMetricEventItem(x: InspectorListItem): x is InspectorListItemMetricEvent {
    return x.type === 'metric-event'
}

function isNotebookComment(x: InspectorListItem): x is InspectorListItemNotebookComment {
    if (x.type !== 'comment') {
        return false
    }
    return 'source' in x && x.source === 'notebook'
}

function isComment(x: InspectorListItem): x is InspectorListItemComment {
    if (x.type !== 'comment') {
        return false
    }
    return 'source' in x && x.source === 'comment'
}

function isAnyComment(x: InspectorListItem): x is InspectorListItemComment | InspectorListItemNotebookComment {
    return x.type === 'comment'
}

function isEmojiComment(x: InspectorListItem): x is InspectorListItemComment {
    return isComment(x) && !!x.data.item_context?.is_emoji && !!x.data.content && isSingleEmoji(x.data.content)
}

function PlayerSeekbarTick({
    item,
    endTimeMs,
    zIndex,
    onClick,
    primaryProperties,
    offsetPx = 0,
    quill,
}: {
    item:
        | InspectorListItemComment
        | InspectorListItemNotebookComment
        | InspectorListItemEvent
        | InspectorListItemExperimentVariant
        | InspectorListItemMetricEvent
    endTimeMs: number
    zIndex: number
    onClick: (e: React.MouseEvent) => void
    primaryProperties: Record<string, string>
    offsetPx?: number
    quill: boolean
}): JSX.Element | null {
    const floatingContainer = useFloatingContainer()
    const position = (item.timeInRecording / endTimeMs) * 100

    if (position < 0 || position > 100) {
        return null
    }

    const primaryPropertyKey = isEventItem(item) ? getPrimaryPropertyForEvent(item.data.event, primaryProperties) : null
    const primaryValue = primaryPropertyKey && isEventItem(item) ? item.data.properties?.[primaryPropertyKey] : null

    const reportTooltipShown = (): void => {
        posthog.capture('player seekbar tick tooltip shown', {
            item_type: item.type,
            ...(isEventItem(item) && { event: item.data.event }),
        })
    }
    const title = isExperimentVariantItem(item) ? (
        <>
            Saw variant "{item.data.variant}" of {item.data.experimentName}
        </>
    ) : isMetricEventItem(item) ? (
        <>
            Fired a {item.data.metricName} event ({item.data.experimentName})
        </>
    ) : isEventItem(item) ? (
        <>
            {item.data.event === '$autocapture' ? (
                <>{autoCaptureEventToDescription(item.data)}</>
            ) : (
                <PropertyKeyInfo
                    className="font-medium"
                    disableIcon
                    disablePopover
                    ellipsis={true}
                    type={TaxonomicFilterGroupType.Events}
                    value={item.data.event}
                />
            )}
            {primaryValue != null && primaryValue !== '' ? (
                <span className="ml-2 opacity-75">{String(primaryValue)}</span>
            ) : null}
        </>
    ) : isNotebookComment(item) ? (
        item.data.comment
    ) : (
        <div className="flex flex-col px-4 py-2 gap-y-2">
            {item.data.rich_content ? (
                <LazyRichContentPreview content={item.data.rich_content} className="rounded-none" />
            ) : (
                <LazyTextContent text={item.data.content ?? ''} data-attr="PlayerSeekbarTicks--text-content" />
            )}
            {quill ? (
                <span className="ph-no-capture flex items-center gap-1.5">
                    <QuillUserAvatar user={item.data.created_by} size="xs" />
                    {item.data.created_by?.first_name || item.data.created_by?.email}
                </span>
            ) : (
                <ProfilePicture user={item.data.created_by} showName size="md" type="person" />
            )}
        </div>
    )
    const glyph = isEmojiComment(item) ? (
        <div className="PlayerSeekbarTick__emoji">{item.data.content}</div>
    ) : isAnyComment(item) ? (
        <div className="PlayerSeekbarTick__comment">
            <IconComment />
        </div>
    ) : (
        <div className="PlayerSeekbarTick__line" />
    )

    return (
        <div
            className={clsx('PlayerSeekbarTick', item.highlightColor && `PlayerSeekbarTick--${item.highlightColor}`)}
            // eslint-disable-next-line react/forbid-dom-props
            style={{
                left: offsetPx ? `calc(${position}% + ${offsetPx}px)` : `${position}%`,
                zIndex: zIndex,
            }}
            onClick={onClick}
        >
            {quill ? (
                <QuillTooltip onOpenChange={(open) => open && reportTooltipShown()}>
                    <TooltipTrigger delay={10} render={glyph} />
                    <TooltipContent align="start" container={floatingContainer ?? undefined}>
                        {title}
                    </TooltipContent>
                </QuillTooltip>
            ) : (
                <Tooltip placement="top-start" delayMs={10} onOpen={reportTooltipShown} title={title}>
                    {glyph}
                </Tooltip>
            )}
        </div>
    )
}

const MemoisedPlayerSeekbarTicks = memo(
    function PlayerSeekbarTicksInner({
        seekbarItems,
        endTimeMs,
        seekToTime,
        primaryProperties,
        ticksRef,
        containerWidth,
        quill,
    }: {
        seekbarItems: (
            | InspectorListItemEvent
            | InspectorListItemComment
            | InspectorListItemNotebookComment
            | InspectorListItemExperimentVariant
            | InspectorListItemMetricEvent
        )[]
        endTimeMs: number
        seekToTime: (timeInMilliseconds: number) => void
        primaryProperties: Record<string, string>
        ticksRef: (node: HTMLDivElement | null) => void
        containerWidth: number
        quill: boolean
    }): JSX.Element {
        const glyphOffsets = useMemo(() => {
            const glyphs: SeekbarGlyph[] = []
            seekbarItems.forEach((item, index) => {
                if (!isAnyComment(item)) {
                    return
                }
                const position = (item.timeInRecording / endTimeMs) * 100
                if (position < 0 || position > 100) {
                    return
                }
                glyphs.push({
                    index,
                    position,
                    widthPx: isEmojiComment(item) ? EMOJI_TICK_WIDTH_PX : COMMENT_TICK_WIDTH_PX,
                })
            })
            return resolveOverlappingGlyphs(glyphs, containerWidth)
        }, [seekbarItems, endTimeMs, containerWidth])

        return (
            <div className="PlayerSeekbarTicks" ref={ticksRef}>
                {seekbarItems.map((item, i) => {
                    return (
                        <PlayerSeekbarTick
                            key={item.data.id}
                            item={item}
                            endTimeMs={endTimeMs}
                            zIndex={i + (item.highlightColor ? 1000 : 0)}
                            onClick={(e) => {
                                e.stopPropagation()
                                seekToTime(item.timeInRecording)
                            }}
                            primaryProperties={primaryProperties}
                            offsetPx={glyphOffsets.get(i)}
                            quill={quill}
                        />
                    )
                })}
            </div>
        )
    },
    (prev, next) => {
        const seekbarItemsAreEqual =
            prev.seekbarItems.length === next.seekbarItems.length &&
            prev.seekbarItems.every((item, i) => item.data.id === next.seekbarItems[i].data.id)

        return (
            seekbarItemsAreEqual &&
            prev.endTimeMs === next.endTimeMs &&
            prev.seekToTime === next.seekToTime &&
            prev.primaryProperties === next.primaryProperties &&
            prev.containerWidth === next.containerWidth &&
            prev.quill === next.quill
        )
    }
)

export function PlayerSeekbarTicks({
    seekbarItems,
    endTimeMs,
    seekToTime,
    quill = false,
}: {
    seekbarItems: (
        | InspectorListItemEvent
        | InspectorListItemComment
        | InspectorListItemNotebookComment
        | InspectorListItemExperimentVariant
        | InspectorListItemMetricEvent
    )[]
    endTimeMs: number
    seekToTime: (timeInMilliseconds: number) => void
    quill?: boolean
}): JSX.Element {
    const { primaryProperties } = useValues(primaryEventPropertiesModel)
    const { ensureLoadedForEvents } = useActions(primaryEventPropertiesModel)
    const { ref: ticksRef, width: containerWidth } = useResizeObserver<HTMLDivElement>({})
    const distinctEventNames = useMemo(
        () => Array.from(new Set(seekbarItems.filter(isEventItem).map((i) => i.data.event))),
        [seekbarItems]
    )
    useEffect(() => {
        ensureLoadedForEvents(distinctEventNames)
    }, [distinctEventNames, ensureLoadedForEvents])

    return (
        <MemoisedPlayerSeekbarTicks
            seekbarItems={seekbarItems}
            endTimeMs={endTimeMs}
            seekToTime={seekToTime}
            primaryProperties={primaryProperties}
            ticksRef={ticksRef}
            containerWidth={containerWidth ?? 0}
            quill={quill}
        />
    )
}
