import { createElement } from 'react'

import { ChartDisplayIcon } from 'lib/components/ChartFilter/ChartDisplayIcon'

import type { MenuAction } from '../../menu/menuAction'
import type { PanelMenuContext } from '../core/panelDefinition'
import { CLICK_MENU, CLICK_NONE, type ChartClickAction } from './chartClick'
import { changeVizOption, changeVizType, vizOptionsOf } from './chartConfigEdits'
import {
    DEFAULT_OPTION_GROUP,
    chartOptionFields,
    choiceLabel,
    optionAt,
    optionFallback,
    optionSlug,
} from './chartOptionFields'
import type { ChartConfig } from './chartSpec'
import { type DisplayOptions, displayOptionsFor } from './options/displayOptions'
import { type OptionValue, VIZ_SECTIONS, type VizDefinition, type VizSpec } from './vizTypes'

type MenuViz = VizSpec & Pick<VizDefinition, 'optionEditors'>

function optionActions(
    viz: MenuViz,
    { panel, setConfig, disabledReason }: PanelMenuContext<ChartConfig>,
    displayOptions: DisplayOptions | undefined
): MenuAction[] {
    const options = vizOptionsOf(panel.config)
    // Grouped options are set in the Edit panel only, so the menu stays short.
    const host = displayOptionsFor(displayOptions, viz)
    const fields = chartOptionFields(viz, options, host).filter((field) => field.group === DEFAULT_OPTION_GROUP)
    return fields.flatMap((field): MenuAction[] => {
        const { key, label } = field
        const dataAttr = `dashboard-v2-chart-option-${optionSlug(key)}`
        const value = optionAt(options, key)
        const shown = value ?? optionFallback(field)
        const setOption = (next: OptionValue | undefined): void =>
            changeVizOption(panel.config, key, next, 'menu', setConfig)
        if (field.control === 'switch') {
            const checked = shown === true
            return [{ key, label, dataAttr, disabledReason, checked, onSelect: () => setOption(!checked) }]
        }
        if (field.control === 'choice') {
            return [
                {
                    key,
                    label,
                    dataAttr,
                    disabledReason,
                    choice: true,
                    submenu: field.choices.map((choice) => ({
                        key: choice,
                        label: choiceLabel(choice, field.labels),
                        dataAttr: `${dataAttr}-${choice}`,
                        disabledReason,
                        checked: shown === choice,
                        onSelect: () => setOption(choice),
                    })),
                },
            ]
        }
        const Editor = viz.optionEditors?.[key]
        if (!Editor) {
            return []
        }
        const inlineForm = createElement(Editor, { value: shown, onChange: setOption, disabledReason })
        return [{ key, label, dataAttr, disabledReason, inlineForm }]
    })
}

/**
 * The chart's own menu entries: a "Chart type" submenu that switches the kind of chart, and the options the current
 * kind declares in its schema. Switching kind keeps the query and the options the new kind also has.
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
    defaultClick?: string,
    displayOptions?: DisplayOptions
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
                    onSelect: () => changeVizType(panel.config, viz, 'menu', setConfig),
                })),
        },
    ]
    if (current?.clickable && clickActions.length > 0) {
        actions.push(clickChoiceAction(clickActions, defaultClick, context))
    }
    const options = current ? optionActions(current, context, displayOptions) : []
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
