import { createElement } from 'react'

import {
    type FilterControlProps,
    type FilterDefinition,
    type FilterEditorProps,
    type FilterPickerProps,
    defineFilter,
} from '../filterDefinition'
import { VariableEditor } from './VariableEditor'
import { VariableFilter, type VariableOptionsLoader } from './VariableFilter'
import {
    VARIABLE_FILTER_TYPE,
    type VariableFilterConfig,
    type VariableFilterValue,
    type VariableSource,
    variableFilterSpec,
} from './variableFilterSpec'

const NEW_VARIABLE = { id: 'new', type: VARIABLE_FILTER_TYPE, config: { name: '', source: 'custom' as const } }

/**
 * Named values that queries refer to, such as `$service`. The host's runner fills them in, so any query language can
 * use them. `loadOptions` runs a `query` variable's options query; left out, only fixed lists and text boxes are offered.
 */
export function createVariableFilter({
    loadOptions,
    queryHint,
}: { loadOptions?: VariableOptionsLoader; queryHint?: string } = {}): FilterDefinition {
    const sources: VariableSource[] = loadOptions
        ? ['custom', 'textbox', 'interval', 'query']
        : ['custom', 'textbox', 'interval']
    return defineFilter<VariableFilterConfig, VariableFilterValue>({
        ...variableFilterSpec(),
        Control: (props: FilterControlProps<VariableFilterConfig, VariableFilterValue>) =>
            createElement(VariableFilter, { ...props, loadOptions }),
        Editor: (props: FilterEditorProps<VariableFilterConfig>) =>
            createElement(VariableEditor, { ...props, sources, queryHint }),
        Picker: ({ filters, onPick, onClose }: FilterPickerProps<VariableFilterConfig, VariableFilterValue>) =>
            createElement(VariableEditor, {
                filter: NEW_VARIABLE,
                others: filters,
                sources,
                queryHint,
                onSave: ({ label, config }) => onPick({ type: VARIABLE_FILTER_TYPE, label, config }),
                onCancel: onClose,
            }),
    })
}
