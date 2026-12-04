import React, { useCallback, useEffect, useMemo } from 'react'

import { ChartHoverContext, ChartLayoutContext } from '../../core/chart-context'
import type { ChartHoverContextValue, ChartLayoutContextValue } from '../../core/chart-context'
import { ChartShell, useCanvasBounds } from '../../core/chart-shell'
import { ChartErrorBoundary } from '../../core/ChartErrorBoundary'
import { dimColor, resolveCssColor, toSrgbColor } from '../../core/color-utils'
import { createDensityRamp, normalizeDensity, resolveDensityScale } from '../../core/density-ramp'
import { useChartCanvas } from '../../core/hooks/useChartCanvas'
import { useChartDraw } from '../../core/hooks/useChartDraw'
import { markPaintPending } from '../../core/paint-state'
import { DEFAULT_CHART_COLORS, useResolvedChartTheme } from '../../core/theme'
import type { ChartDrawArgs, ChartMargins, ChartScales } from '../../core/types'
import { defaultResolveValue } from '../../core/types'
import { Tooltip } from '../../overlays/Tooltip'
import { computeMapLayout, type MapLayout, type MapPlot } from './choropleth-layout'
import { ChoroplethTooltip } from './ChoroplethTooltip'
import { drawChoropleth, drawChoroplethHover, type ChoroplethPaint } from './draw-choropleth'
import type { ChoroplethDatum, ChoroplethMapProps, ChoroplethTooltipContext } from './types'
import { modelShowsDot, useChoroplethInteraction, type ChoroplethModel } from './useChoroplethInteraction'
import { useMapGeography } from './useMapGeography'

const MARGINS: ChartMargins = { top: 4, right: 4, bottom: 4, left: 4 }
const HOVER_ANIMATION_MS = 150
const FALLBACK_INK = '#808080'
const LAND_ALPHA = 0.14
const COUNTRY_BORDER_ALPHA = 0.5
const NO_SCALES: ChartScales = { x: () => undefined, y: () => 0, yTicks: () => [] }

function defaultValueFormatter(value: number): string {
    return value.toLocaleString()
}

export function ChoroplethMap<Meta = unknown>({ onError, ...rest }: ChoroplethMapProps<Meta>): React.ReactElement {
    const resetKey = useMemo(() => [rest.geography, rest.data], [rest.geography, rest.data])
    return (
        <ChartErrorBoundary onError={onError} resetKey={resetKey}>
            <ChoroplethMapInner {...rest} />
        </ChartErrorBoundary>
    )
}

function ChoroplethMapInner<Meta = unknown>({
    geography: geographyKind,
    data,
    theme: themeProp,
    config,
    tooltip,
    onAreaClick,
    className,
    dataAttr,
    children,
}: Omit<ChoroplethMapProps<Meta>, 'onError'>): React.ReactElement {
    const theme = useResolvedChartTheme(themeProp)
    const {
        colorScale: requestedColorScale = 'auto',
        color,
        valueFormatter = defaultValueFormatter,
        tooltip: tooltipConfig,
    } = config ?? {}
    const showTooltip = tooltipConfig?.enabled !== false

    const geography = useMapGeography(geographyKind)
    const { canvasRef, overlayCanvasRef, wrapperRef, dimensions, ctx, overlayCtx } = useChartCanvas({
        margins: MARGINS,
    })

    const plot = useMemo<MapPlot | null>(
        () =>
            dimensions
                ? {
                      left: dimensions.plotLeft,
                      top: dimensions.plotTop,
                      width: dimensions.plotWidth,
                      height: dimensions.plotHeight,
                  }
                : null,
        [dimensions]
    )
    const layout = useMemo<MapLayout | null>(
        () => (geography && plot ? computeMapLayout(geography, plot) : null),
        [geography, plot]
    )

    const matched = useMemo(() => {
        if (!geography) {
            return null
        }
        const byId = new Map<string, ChoroplethDatum<Meta>>()
        for (const datum of data) {
            byId.set(datum.id, datum)
        }
        const aligned = geography.areas.map((area) => (area.id ? byId.get(area.id) : undefined))
        const values = aligned.flatMap((datum) => (datum && Number.isFinite(datum.value) ? [datum.value] : []))
        return {
            aligned,
            values,
            total: values.reduce((sum, value) => sum + Math.max(0, value), 0),
            max: values.reduce((max, value) => Math.max(max, value), 0),
        }
    }, [geography, data])

    // A `var(--…)` accent has to be resolved for the canvas. `useChartTheme` returns a new but equal
    // palette on any class change on <html> or <body>, so the key is the color itself: a new paint
    // rebuilds the model, which clears the hover and its tooltip.
    const firstPaletteColor = theme.colors[0]
    const accent = useMemo(
        () => resolveCssColor(color || firstPaletteColor || DEFAULT_CHART_COLORS[0]),
        [color, firstPaletteColor]
    )

    const paint = useMemo<ChoroplethPaint | null>(() => {
        if (!matched) {
            return null
        }
        // Theme colors can be `oklch()`, which `dimColor` can't parse.
        const ink = toSrgbColor(theme.axisColor ?? FALLBACK_INK)
        const scale = resolveDensityScale(matched.values, requestedColorScale)
        const ramp = createDensityRamp(accent)
        return {
            fills: matched.aligned.map((datum) =>
                datum && datum.value > 0 ? ramp(normalizeDensity(datum.value, matched.max, scale)) : null
            ),
            landColor: dimColor(ink, LAND_ALPHA),
            borderColor: theme.backgroundColor ?? '#ffffff',
            countryBorderColor: dimColor(ink, COUNTRY_BORDER_ALPHA),
        }
    }, [matched, requestedColorScale, accent, theme.axisColor, theme.backgroundColor])

    const model = useMemo<ChoroplethModel<Meta> | null>(
        () =>
            geography && layout && matched && paint
                ? {
                      geography,
                      layout,
                      data: matched.aligned,
                      fills: paint.fills,
                      landColor: paint.landColor,
                      total: matched.total,
                  }
                : null,
        [geography, layout, matched, paint]
    )

    // The draw loop repaints the hover layer when `scales` changes identity, and which areas show
    // a dot depends on the fills.
    const scales = useMemo<ChartScales | null>(() => (model ? { ...NO_SCALES } : null), [model])

    const { hoverIndex, hoverPosition, tooltipCtx, handlers } = useChoroplethInteraction<Meta>({
        model,
        canvasRef,
        wrapperRef,
        showTooltip,
        onAreaClick,
    })

    const drawStatic = useCallback(
        ({ ctx: drawCtx }: ChartDrawArgs) => {
            if (layout && paint) {
                drawChoropleth(drawCtx, layout, paint)
            }
        },
        [layout, paint]
    )
    const hoverColor = theme.crosshairColor ?? theme.axisColor ?? FALLBACK_INK
    const drawHover = useCallback(
        ({ ctx: drawCtx, hoverIndex: index, hoverProgress }: ChartDrawArgs): boolean =>
            model
                ? drawChoroplethHover(drawCtx, model.layout, index, {
                      color: hoverColor,
                      asDot: modelShowsDot(model, index),
                      progress: hoverProgress,
                  })
                : false,
        [model, hoverColor]
    )

    useChartDraw({
        ctx,
        overlayCtx,
        dimensions,
        scales,
        hoverIndex,
        hoverPosition,
        theme,
        drawStatic,
        drawHover,
        hoverAnimationMs: HOVER_ANIMATION_MS,
    })

    // The draw loop marks an empty canvas as painted, so a snapshot runner would capture the map
    // before its shapes finish loading.
    useEffect(() => {
        if (ctx && !geography) {
            markPaintPending(ctx.canvas)
        }
    }, [ctx, geography])

    const renderTooltip =
        tooltip ??
        ((tooltipContext: ChoroplethTooltipContext<Meta>): React.ReactNode => (
            <ChoroplethTooltip ctx={tooltipContext} valueFormatter={valueFormatter} />
        ))

    const canvasBounds = useCanvasBounds(canvasRef)
    const layoutValue = useMemo<ChartLayoutContextValue | null>(
        () =>
            scales && dimensions
                ? {
                      scales,
                      dimensions,
                      labels: [],
                      series: [],
                      theme,
                      resolvePositionValue: defaultResolveValue,
                      canvasBounds,
                      axis: { orientation: 'vertical', xTickFormatter: undefined, isPercent: false },
                      yGutters: [],
                  }
                : null,
        [scales, dimensions, theme, canvasBounds]
    )
    const hoverValue = useMemo<ChartHoverContextValue>(() => ({ hoverIndex }), [hoverIndex])

    const withData = matched ? matched.aligned.filter(Boolean).length : 0
    const ariaLabel = geography
        ? `Map of ${geographyKind}, ${withData} of ${geography.areas.length} areas with data`
        : `Map of ${geographyKind}, loading`

    return (
        <ChartLayoutContext.Provider value={layoutValue}>
            <ChartHoverContext.Provider value={hoverValue}>
                <ChartShell
                    wrapperRef={wrapperRef}
                    canvasRef={canvasRef}
                    overlayCanvasRef={overlayCanvasRef}
                    className={className}
                    dataAttr={dataAttr}
                    pointer={hoverIndex >= 0 && !!onAreaClick}
                    ariaLabel={ariaLabel}
                    handlers={handlers}
                    showOverlay={!!layoutValue}
                >
                    {children}
                    {tooltipCtx && showTooltip ? (
                        <Tooltip context={tooltipCtx} renderTooltip={renderTooltip as never} placement="cursor" />
                    ) : null}
                </ChartShell>
            </ChartHoverContext.Provider>
        </ChartLayoutContext.Provider>
    )
}
