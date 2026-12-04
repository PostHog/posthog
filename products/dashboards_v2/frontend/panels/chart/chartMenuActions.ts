import { createElement } from 'react'
import { z } from 'zod'

import { ChartDisplayIcon } from 'lib/components/ChartFilter/ChartDisplayIcon'

import type { MenuAction } from '../../menu/menuAction'
import type { PanelMenuContext } from '../core/panelDefinition'
import { CLICK_MENU, CLICK_NONE, type ChartClickAction } from './chartClick'
import type { ChartConfig } from './chartSpec'
import { VIZ_SECTIONS, type VizDefinition, type VizSpec } from './vizTypes'

type Options = Record<string, unknown>

function optionLabel(key: string, field: z.ZodType): string {
    return field.description ?? key.charAt(0).toUpperCase() + key.slice(1)
}

type MenuViz = VizSpec & Pick<VizDefinition, 'optionEditors'>

/** A menu entry for each option a kind of chart declares: the chart's own form when it has one, else a checkbox for a
 * boolean and a submenu of choices for an enum. */
function optionActions(
    viz: MenuViz,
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
            const Editor = viz.optionEditors?.[key]
            if (Editor) {
                const inlineForm = createElement(Editor, {
                    value: options[key],
                    onChange: (value) => setOption(key, value),
                    disabledReason,
                })
                return [{ key, label, dataAttr, disabledReason, inlineForm }]
            }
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
 * kind declares in its schema. Switching kind keeps the query and drops options the new kind does not have.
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

function sectionRank(viz: VizSpec): number {
    return viz.section ? VIZ_SECTIONS.indexOf(viz.section) : VIZ_SECTIONS.length
}

export function chartMenuActions(
    vizTypes: MenuViz[],
    context: PanelMenuContext<ChartConfig>,
    clickActions: ChartClickAction[] = [],
    defaultClick?: string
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
            submenu: [...vizTypes]
                .sort((a, b) => sectionRank(a) - sectionRank(b))
                .map((viz) => ({
                    key: viz.type,
                    label: viz.label,
                    section: viz.section,
                    icon: viz.icon ? createElement(ChartDisplayIcon, { icon: viz.icon }) : undefined,
                    dataAttr: `dashboard-v2-chart-type-${viz.type}`,
                    disabledReason,
                    checked: viz.type === panel.config.viz.type,
                    onSelect: () => setConfig({ ...panel.config, viz: { type: viz.type } }),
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
