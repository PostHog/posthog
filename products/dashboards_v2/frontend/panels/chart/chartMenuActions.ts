import { createElement } from 'react'

import { ChartDisplayIcon } from 'lib/components/ChartFilter/ChartDisplayIcon'

import type { MenuAction } from '../../menu/menuAction'
import type { PanelMenuContext } from '../core/panelDefinition'
import { CLICK_MENU, CLICK_NONE, type ChartClickAction } from './chartClick'
import { withVizOption, withVizType } from './chartConfigEdits'
import { captureChartOptionChanged, captureChartTypeChanged } from './chartEditTracking'
import { chartOptionFields, choiceLabel } from './chartOptionFields'
import type { ChartConfig } from './chartSpec'
import { VIZ_SECTIONS, type VizSpec } from './vizTypes'

/** A menu entry for each option a kind of chart declares: a checkbox for a boolean, a submenu of choices for an enum. */
function optionActions(
    viz: VizSpec,
    { panel, setConfig, disabledReason }: PanelMenuContext<ChartConfig>
): MenuAction[] {
    const options = (panel.config.viz.options ?? {}) as Record<string, unknown>
    return chartOptionFields(viz).map(({ key, label, ...field }): MenuAction => {
        const dataAttr = `dashboard-v2-chart-option-${key}`
        const setOption = (value: unknown): void => {
            if (options[key] === value) {
                return
            }
            captureChartOptionChanged(viz.type, key, 'menu')
            setConfig(withVizOption(panel.config, key, value))
        }
        if (field.control === 'switch') {
            const checked = options[key] === true
            return { key, label, dataAttr, disabledReason, checked, onSelect: () => setOption(!checked) }
        }
        return {
            key,
            label,
            dataAttr,
            disabledReason,
            choice: true,
            submenu: field.choices.map((value) => ({
                key: value,
                label: choiceLabel(value),
                dataAttr: `${dataAttr}-${value}`,
                disabledReason,
                checked: options[key] === value,
                onSelect: () => setOption(value),
            })),
        }
    })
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
    vizTypes: VizSpec[],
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
                    onSelect: () => {
                        // A menu's checked item can be picked again, and a switch of kind drops the options.
                        if (viz.type === panel.config.viz.type) {
                            return
                        }
                        captureChartTypeChanged(panel.config.viz.type, viz.type, 'menu')
                        setConfig(withVizType(panel.config, viz.type))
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
