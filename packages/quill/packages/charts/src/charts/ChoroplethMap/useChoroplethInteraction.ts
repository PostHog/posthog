import React, { useCallback, useEffect, useMemo } from 'react'

import { originatesInInteractiveOverlay } from '../../core/dom-events'
import { useLatest } from '../../core/hooks/useLatest'
import { useTapTracking } from '../../core/hooks/useTapTracking'
import { useTooltipLifecycle } from '../../core/hooks/useTooltipLifecycle'
import type { Series, TooltipContext } from '../../core/types'
import { areaAt, type MapLayout } from './choropleth-layout'
import type { MapGeography } from './geography'
import type { ChoroplethAreaDatum, ChoroplethDatum, ChoroplethTooltipContext } from './types'

export interface ChoroplethModel<Meta> {
    geography: MapGeography
    layout: MapLayout
    /** The datum for each area, index-aligned with `geography.areas`. */
    data: (ChoroplethDatum<Meta> | undefined)[]
    fills: (string | null)[]
    landColor: string
    total: number
}

export function modelShowsDot(model: ChoroplethModel<unknown>, index: number): boolean {
    return !!model.layout.areas[index]?.dot && model.fills[index] !== null
}

function areaDatum<Meta>(model: ChoroplethModel<Meta>, index: number): ChoroplethAreaDatum<Meta> | null {
    const area = model.geography.areas[index]
    if (!area?.id) {
        return null
    }
    const datum = model.data[index]
    return { id: area.id, name: datum?.label ?? area.name, value: datum ? datum.value : null, meta: datum?.meta }
}

function buildTooltipCtx<Meta>(
    model: ChoroplethModel<Meta>,
    index: number,
    area: ChoroplethAreaDatum<Meta>,
    cursor: { x: number; y: number } | null,
    canvasBounds: DOMRect
): ChoroplethTooltipContext<Meta> {
    const projected = model.layout.areas[index]
    const [x0, y0, x1, y1] = projected.bounds
    const position =
        modelShowsDot(model, index) && projected.dot ? projected.dot : { x: (x0 + x1) / 2, y: (y0 + y1) / 2 }
    const color = model.fills[index] ?? model.landColor
    const value = area.value ?? 0
    const series: Series<Meta> = { key: area.id, label: area.name, data: [value], color, meta: area.meta }
    return {
        dataIndex: index,
        label: area.name,
        seriesData: [{ series, value, color, fraction: model.total > 0 ? value / model.total : undefined }],
        position,
        hoverPosition: cursor,
        canvasBounds,
        isPinned: false,
        area,
        total: model.total,
    }
}

interface UseChoroplethInteractionOptions<Meta> {
    model: ChoroplethModel<Meta> | null
    canvasRef: React.RefObject<HTMLCanvasElement>
    wrapperRef: React.RefObject<HTMLDivElement>
    showTooltip: boolean
    onAreaClick?: (area: ChoroplethAreaDatum<Meta>) => void
}

interface UseChoroplethInteractionResult<Meta> {
    hoverIndex: number
    hoverPosition: { x: number; y: number } | null
    tooltipCtx: ChoroplethTooltipContext<Meta> | null
    handlers: {
        onMouseMove: (e: React.MouseEvent<HTMLDivElement>) => void
        onMouseLeave: () => void
        onClick: (e: React.MouseEvent<HTMLDivElement>) => void
        onPointerDown: (e: React.PointerEvent<HTMLDivElement>) => void
    }
}

function cursorIn(e: React.MouseEvent<HTMLDivElement>): { x: number; y: number } {
    const rect = e.currentTarget.getBoundingClientRect()
    return { x: e.clientX - rect.left, y: e.clientY - rect.top }
}

export function useChoroplethInteraction<Meta = unknown>({
    model,
    canvasRef,
    wrapperRef,
    showTooltip,
    onAreaClick,
}: UseChoroplethInteractionOptions<Meta>): UseChoroplethInteractionResult<Meta> {
    const modelRef = useLatest(model)

    const hitAt = useCallback(
        (cursor: { x: number; y: number }): { index: number; area: ChoroplethAreaDatum<Meta> } | null => {
            const current = modelRef.current
            if (!current) {
                return null
            }
            const index = areaAt(current.layout, (i) => modelShowsDot(current, i), cursor.x, cursor.y)
            const area = index >= 0 ? areaDatum(current, index) : null
            return area ? { index, area } : null
        },
        [modelRef]
    )

    const rebuildPinnedCtx = useCallback(
        (prev: TooltipContext<Meta>): TooltipContext<Meta> | null => {
            const current = modelRef.current
            const area = current ? areaDatum(current, prev.dataIndex) : null
            if (!current || !area) {
                return null
            }
            const canvasBounds = canvasRef.current?.getBoundingClientRect() ?? new DOMRect()
            return buildTooltipCtx(current, prev.dataIndex, area, prev.hoverPosition, canvasBounds)
        },
        [modelRef, canvasRef]
    )

    const { hoverIndex, hoverPosition, tooltipCtx, isPinned, setHover, setTooltipCtx, clearTooltip } =
        useTooltipLifecycle<Meta>({ wrapperRef, rebuildPinnedCtx, rebuildDeps: [model] })

    useEffect(() => {
        if (!isPinned) {
            clearTooltip()
        }
    }, [model, isPinned, clearTooltip])

    useEffect(() => {
        if (!showTooltip) {
            setTooltipCtx(null)
        }
    }, [showTooltip, setTooltipCtx])

    const show = useCallback(
        (hit: { index: number; area: ChoroplethAreaDatum<Meta> }, cursor: { x: number; y: number }) => {
            const current = modelRef.current
            if (!current) {
                return
            }
            // Only the tooltip reads the cursor. Without one, a constant position lets React skip the
            // state update on every mouse move inside the same area.
            setHover(hit.index, showTooltip ? cursor : null)
            if (showTooltip) {
                const canvasBounds = canvasRef.current?.getBoundingClientRect() ?? new DOMRect()
                setTooltipCtx(buildTooltipCtx(current, hit.index, hit.area, cursor, canvasBounds))
            }
        },
        [modelRef, showTooltip, setHover, setTooltipCtx, canvasRef]
    )

    const onMouseMove = useCallback(
        (e: React.MouseEvent<HTMLDivElement>) => {
            if (originatesInInteractiveOverlay(e)) {
                clearTooltip()
                return
            }
            const cursor = cursorIn(e)
            const hit = hitAt(cursor)
            if (hit) {
                show(hit, cursor)
            } else {
                clearTooltip()
            }
        },
        [hitAt, show, clearTooltip]
    )

    // As on the other charts, the first tap on an area shows its tooltip, and only a tap on the area
    // already showing one fires the click handler.
    const { lastPointerTypeRef, tapDownTooltipIndexRef, onPointerDown } = useTapTracking(tooltipCtx)

    const onClick = useCallback(
        (e: React.MouseEvent<HTMLDivElement>) => {
            if (originatesInInteractiveOverlay(e)) {
                return
            }
            const cursor = cursorIn(e)
            const hit = hitAt(cursor)
            if (!hit) {
                if (lastPointerTypeRef.current === 'touch') {
                    clearTooltip()
                }
                return
            }
            if (lastPointerTypeRef.current === 'touch' && hit.index !== tapDownTooltipIndexRef.current) {
                show(hit, cursor)
                if (showTooltip) {
                    return
                }
            }
            onAreaClick?.(hit.area)
        },
        [hitAt, show, clearTooltip, lastPointerTypeRef, tapDownTooltipIndexRef, showTooltip, onAreaClick]
    )

    const handlers = useMemo(
        () => ({ onMouseMove, onMouseLeave: clearTooltip, onClick, onPointerDown }),
        [onMouseMove, clearTooltip, onClick, onPointerDown]
    )

    // Every context the lifecycle holds came from `buildTooltipCtx`, so the map fields are present.
    return { hoverIndex, hoverPosition, tooltipCtx: tooltipCtx as ChoroplethTooltipContext<Meta> | null, handlers }
}
