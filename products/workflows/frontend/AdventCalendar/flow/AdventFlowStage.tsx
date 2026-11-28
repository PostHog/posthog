import './AdventFlowStage.scss'

import { useActions, useValues } from 'kea'
import { CSSProperties, Fragment, MouseEvent, ReactNode, useCallback, useEffect, useMemo, useRef } from 'react'

import { cn } from 'lib/utils/css-classes'

import { adventCalendarLogic } from '../adventCalendarLogic'
import { ADVENT_LAST_DAY } from '../adventContent'
import { AdventDoor, AdventPoint } from '../adventGraph'
import { adventPaletteStyle } from '../adventPalette'
import { useAdventEscape } from '../useAdventEscape'
import { useAdventStageSize } from '../useAdventStageSize'
import { AdventFlowCard } from './AdventFlowCard'
import { AdventFlowEdges } from './AdventFlowEdges'
import { AdventFlowFit, adventFlowOrientation } from './adventFlowFit'
import { AdventFlowEdge, AdventFlowLayout, adventFlowLayout, AdventFlowNode } from './adventFlowLayout'
import { AdventFlowExitNote, AdventFlowStep, AdventFlowStepProps } from './AdventFlowStep'
import { useAdventFlowHover } from './useAdventFlowHover'
import { useAdventFlowViewport } from './useAdventFlowViewport'
import { useAdventFlowWake } from './useAdventFlowWake'

const DOT_GAP = 36
export const ADVENT_FLOW_OPENING_MS = 2400
const OPENING_STYLE = { '--advent-flow-opening': `${ADVENT_FLOW_OPENING_MS}ms` } as CSSProperties
const SHOWN_NODE_AT = 0.65

export interface AdventFlowView {
    toStage: (point: AdventPoint) => AdventPoint
    showNode: (nodeId: string) => void
}

export interface AdventFlowStageProps {
    renderLastDoor?: (step: AdventFlowStepProps) => ReactNode
    isEdgeEmphasized?: (edge: AdventFlowEdge) => boolean
    renderOverlay?: (view: AdventFlowView, layout: AdventFlowLayout) => ReactNode
    exitNote?: AdventFlowExitNote
}

const noEmphasis = (): boolean => false
const ignoreClick = (): void => undefined

function gridOf({ zoom, box }: AdventFlowFit): CSSProperties {
    return {
        '--advent-flow-dot-gap': `${DOT_GAP * zoom}px`,
        '--advent-flow-dot-x': `${box.left}px`,
        '--advent-flow-dot-y': `${box.top}px`,
    } as CSSProperties
}

function useOpening(revealingDoor: AdventDoor | null, drawsLastDoor: boolean, finishReveal: () => void): void {
    const revealingDoorId = revealingDoor?.id ?? null
    const isHandedOff = drawsLastDoor && revealingDoor?.day === ADVENT_LAST_DAY
    useEffect(() => {
        if (!revealingDoorId || isHandedOff) {
            return
        }
        const timer = window.setTimeout(finishReveal, ADVENT_FLOW_OPENING_MS)
        return () => window.clearTimeout(timer)
    }, [revealingDoorId, isHandedOff, finishReveal])
}

export function AdventFlowStage({
    renderLastDoor,
    isEdgeEmphasized = noEmphasis,
    renderOverlay,
    exitNote,
}: AdventFlowStageProps): JSX.Element {
    const { graph, today, selectedDoorId, revealingDoor, pollShares } = useValues(adventCalendarLogic)
    const { activateDoor, clearSelection, finishReveal } = useActions(adventCalendarLogic)
    const { ref, stage } = useAdventStageSize()
    const orientation = adventFlowOrientation(stage)
    const layout = useMemo(() => adventFlowLayout(graph, pollShares, orientation), [graph, pollShares, orientation])
    const { fit, track, rectOnStage } = useAdventFlowViewport(stage, layout, today)
    const { zoom, box } = fit
    const isRows = orientation === 'rows'
    const isOwnScroll = useRef(false)
    const showNode = (nodeId: string): void => {
        const node = layout.nodes.find((candidate) => candidate.id === nodeId)
        if (!isRows && node && track.current) {
            const before = track.current.scrollTop
            track.current.scrollTop = (node.tile.y + node.tile.height) * zoom - stage.height * SHOWN_NODE_AT
            isOwnScroll.current = track.current.scrollTop !== before
        }
    }
    const showOpenedDoor = (): void => {
        const node = layout.nodes.find((candidate) => !!revealingDoor && candidate.door?.id === revealingDoor.id)
        if (node) {
            const { y, height } = rectOnStage(node.tile)
            if (y < 0 || y + height > stage.height) {
                showNode(node.id)
            }
        }
    }
    const showOpenedDoorRef = useRef(showOpenedDoor)
    showOpenedDoorRef.current = showOpenedDoor
    const endOpening = useCallback((): void => {
        showOpenedDoorRef.current()
        finishReveal()
    }, [finishReveal])
    useOpening(revealingDoor, !!renderLastDoor, endOpening)

    const hover = useAdventFlowHover()
    const dismiss = useCallback((): void => {
        clearSelection()
        hover.clearHover()
    }, [clearSelection, hover])
    useAdventEscape(!!revealingDoor, endOpening, dismiss)
    useAdventFlowWake(ref)

    const view: AdventFlowView = {
        toStage: ({ x, y }) => rectOnStage({ x, y, width: 0, height: 0 }),
        showNode,
    }
    const onTrackClick = (event: MouseEvent): void => {
        if (!(event.target as Element).closest('button')) {
            if (revealingDoor) {
                endOpening()
            } else {
                dismiss()
            }
        }
    }
    const onColumnScroll = (): void => {
        if (isOwnScroll.current) {
            isOwnScroll.current = false
        } else if (!revealingDoor && hover.card.current?.doorId) {
            dismiss()
        }
    }
    const stepOf = (node: AdventFlowNode): AdventFlowStepProps => ({
        node,
        orientation,
        today,
        isSelected: node.door?.id === selectedDoorId,
        isOpening: !!revealingDoor && node.door?.id === revealingDoor.id,
        onOpened: endOpening,
        onActivate: revealingDoor ? ignoreClick : activateDoor,
        onEnter: hover.onEnter,
        onLeave: hover.onLeave,
        exitNote: node.kind === 'exit' ? exitNote : undefined,
    })

    return (
        <div
            ref={ref}
            className="AdventFlowStage"
            style={{ ...adventPaletteStyle(), ...gridOf(fit), ...OPENING_STYLE }}
            data-attr="advent-stage"
        >
            {zoom > 0 && (
                <>
                    <div
                        ref={track}
                        className={cn('AdventFlowStage__track', !isRows && 'AdventFlowStage__track--column')}
                        onScroll={isRows ? undefined : onColumnScroll}
                        onClick={onTrackClick}
                    >
                        <div className="relative" style={fit.content}>
                            <div
                                className="AdventFlowStage__canvas"
                                style={{
                                    left: box.left,
                                    top: box.top,
                                    width: layout.width,
                                    height: layout.height,
                                    transform: `scale(${zoom})`,
                                }}
                            >
                                <AdventFlowEdges layout={layout} isEdgeEmphasized={isEdgeEmphasized} />
                                {layout.nodes.map((node) => (
                                    <Fragment key={node.id}>
                                        {renderLastDoor && node.door?.day === ADVENT_LAST_DAY ? (
                                            renderLastDoor(stepOf(node))
                                        ) : (
                                            <AdventFlowStep {...stepOf(node)} />
                                        )}
                                    </Fragment>
                                ))}
                            </div>
                        </div>
                    </div>
                    <AdventFlowCard
                        stageRef={ref}
                        stage={stage}
                        layout={layout}
                        zoom={zoom}
                        isRows={isRows}
                        rectOnStage={rectOnStage}
                        hover={hover}
                        onDismiss={dismiss}
                    />
                    {renderOverlay?.(view, layout)}
                </>
            )}
        </div>
    )
}
