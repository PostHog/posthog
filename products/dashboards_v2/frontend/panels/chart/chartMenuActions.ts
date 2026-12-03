import { z } from 'zod'

import type { MenuAction } from '../../menu/menuAction'
import type { PanelMenuContext } from '../core/panelDefinition'
import { CLICK_MENU, CLICK_NONE, type ChartClickAction } from './chartClick'
import type { ChartConfig } from './chartSpec'
import { VIZ_GROUPS, keptOptions, type VizSpec } from './vizTypes'

type Options = Record<string, unknown>

function optionLabel(key: string, field: z.ZodType): string {
    return field.description ?? key.charAt(0).toUpperCase() + key.slice(1)
}

/** A menu entry for each option a kind of chart declares: a checkbox for a boolean, a submenu of choices for an enum. */
function optionActions(
    viz: VizSpec,
    { panel, setConfig, disabledReason }: PanelMenuContext<ChartConfig>
): MenuAction[] {
    if (!(viz.optionsSchema instanceof z.ZodObject)) {
        return []
    }
    const options = (panel.config.viz.options ?? {}) as Options
    const setOption = (key: string, value: unknown): void =>
        setConfig({ ...panel.config, viz: { ...panel.config.viz, options: { ...options, [key]: value } } })

    return Object.entries(viz.optionsSchema.shape as Record<string, z.ZodType>).flatMap(
        ([key, field]): MenuAction[] => {
            const inner = field instanceof z.ZodOptional ? (field.unwrap() as z.ZodType) : field
            const label = optionLabel(key, field)
            const dataAttr = `dashboard-v2-chart-option-${key}`
            if (inner instanceof z.ZodBoolean) {
                const checked = options[key] === true
                return [{ key, label, dataAttr, disabledReason, checked, onSelect: () => setOption(key, !checked) }]
            }
            if (inner instanceof z.ZodEnum) {
                return [
                    {
                        key,
                        label,
                        dataAttr,
                        disabledReason,
                        choice: true,
                        submenu: (inner.options as string[]).map((value) => ({
                            key: value,
                            label: value.charAt(0).toUpperCase() + value.slice(1),
                            dataAttr: `${dataAttr}-${value}`,
                            disabledReason,
                            checked: options[key] === value,
                            onSelect: () => setOption(key, value),
                        })),
                    },
                ]
            }
            return []
        }
    )
}

/**
 * The chart's own menu entries: a "Chart type" submenu that switches the kind of chart, and the options the current
 * kind declares in its schema. Switching kind keeps the query and the options the new kind also takes.
 */
function clickChoiceAction(
    clickActions: ChartClickAction[],
    defaultClick: string | undefined,
    { panel, setConfig, disabledReason }: PanelMenuContext<ChartConfig>
): MenuAction {
    const choices = [
        { key: CLICK_NONE, label: 'Nothing' },
        { key: CLICK_MENU, label: 'Show menu' },
        ...clickActions.map(({ key, label }) => ({ key, label })),
    ]
    const current = panel.config.click ?? defaultClick ?? CLICK_NONE
    return {
        key: 'chart-click',
        group: 'display',
        choice: true,
        label: 'On click',
        dataAttr: 'dashboard-v2-chart-click',
        disabledReason,
        submenu: choices.map((choice) => ({
            key: choice.key,
            label: choice.label,
            dataAttr: `dashboard-v2-chart-click-${choice.key}`,
            disabledReason,
            checked: current === choice.key,
            onSelect: () => setConfig({ ...panel.config, click: choice.key }),
        })),
    }
}

function byGroup(vizTypes: VizSpec[]): VizSpec[] {
    const rank = (viz: VizSpec): number => (viz.group ? VIZ_GROUPS.indexOf(viz.group) : VIZ_GROUPS.length)
    return [...vizTypes].sort((a, b) => rank(a) - rank(b))
}

export function chartMenuActions(
    vizTypes: VizSpec[],
    context: PanelMenuContext<ChartConfig>,
    clickActions: ChartClickAction[] = [],
    defaultClick?: string,
    previews?: { of: (viz: VizSpec) => MenuAction['preview']; suggested: () => string[] }
): MenuAction[] {
    const { panel, setConfig, disabledReason } = context
    const current = vizTypes.find((viz) => viz.type === panel.config.viz.type)
    const actions: MenuAction[] = [
        {
            key: 'chart-type',
            group: 'display',
            choice: true,
            label: 'Chart type',
            dataAttr: 'dashboard-v2-chart-type',
            disabledReason,
            featured: previews && { label: 'Suggested', keys: previews.suggested },
            submenu: byGroup(vizTypes).map((viz) => ({
                key: viz.type,
                label: viz.label,
                dataAttr: `dashboard-v2-chart-type-${viz.type}`,
                disabledReason,
                checked: viz.type === panel.config.viz.type,
                section: viz.group ?? 'Other',
                preview: previews?.of(viz),
                onSelect: () => {
                    const options = keptOptions(viz, panel.config.viz.options)
                    setConfig({ ...panel.config, viz: options ? { type: viz.type, options } : { type: viz.type } })
                },
            })),
        },
    ]
    if (current?.clickable && clickActions.length > 0) {
        actions.push(clickChoiceAction(clickActions, defaultClick, context))
    }
    const options = current ? optionActions(current, context) : []
    if (options.length > 0) {
        actions.push({
            key: 'chart-options',
            group: 'display',
            label: 'Chart options',
            dataAttr: 'dashboard-v2-chart-options',
            disabledReason,
            submenu: options,
        })
    }
    return actions
}
