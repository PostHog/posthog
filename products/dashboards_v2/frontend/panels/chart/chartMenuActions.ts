import { createElement } from 'react'

import { ChartDisplayIcon } from 'lib/components/ChartFilter/ChartDisplayIcon'

import { annotationMenuAction } from '../../annotations/annotationMenuAction'
import { changeAnnotationSettings } from '../../annotations/annotationSettings'
import type { MenuAction } from '../../menu/menuAction'
import type { PanelMenuContext } from '../core/panelDefinition'
import { CLICK_MENU, CLICK_NONE, type ChartClickAction } from './chartClick'
import { changeVizOption, changeVizType, vizOptionsOf } from './chartConfigEdits'
import { chartOptionFields, choiceLabel } from './chartOptionFields'
import type { ChartConfig } from './chartSpec'
import { VIZ_SECTIONS, type VizDefinition, type VizSpec } from './vizTypes'

type MenuViz = VizSpec & Pick<VizDefinition, 'optionEditors'>

/** A menu entry for each option a kind of chart declares: the chart's own form when it has one, else a checkbox for a
 * boolean and a submenu of choices for an enum. */
function optionActions(
    viz: MenuViz,
    { panel, setConfig, disabledReason }: PanelMenuContext<ChartConfig>
): MenuAction[] {
    const options = vizOptionsOf(panel.config)
    return chartOptionFields(viz).map(({ key, label, ...field }): MenuAction => {
        const dataAttr = `dashboard-v2-chart-option-${key}`
        const setOption = (value: unknown): void => changeVizOption(panel.config, key, value, 'menu', setConfig)
        if (field.control === 'switch') {
            const checked = options[key] === true
            return { key, label, dataAttr, disabledReason, checked, onSelect: () => setOption(!checked) }
        }
        if (field.control === 'choice') {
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
        }
        const Editor = viz.optionEditors?.[key]
        const inlineForm = Editor && createElement(Editor, { value: options[key], onChange: setOption, disabledReason })
        return { key, label, dataAttr, disabledReason, inlineForm }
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
                    onSelect: () => changeVizType(panel.config, viz.type, 'menu', setConfig),
                })),
        },
    ]
    if (current?.clickable && clickActions.length > 0) {
        actions.push(clickChoiceAction(clickActions, defaultClick, context))
    }
    // Horizontal bars have no time axis to mark.
    const horizontal = (panel.config.viz.options as { orientation?: string } | undefined)?.orientation === 'horizontal'
    if (current?.drawsAnnotations && !horizontal && context.annotationDefaults) {
        actions.push(
            annotationMenuAction({
                dataAttr: 'dashboard-v2-chart-annotations',
                settings: panel.config.annotations,
                defaultLabel: 'Default',
                inherited: context.annotationDefaults,
                disabledReason,
                onChange: (change) => {
                    const { annotations: _, ...rest } = panel.config
                    const annotations = changeAnnotationSettings(panel.config.annotations, change)
                    setConfig(annotations ? { ...rest, annotations } : rest)
                },
            })
        )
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
