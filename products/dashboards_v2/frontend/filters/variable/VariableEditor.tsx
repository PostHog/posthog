import './VariableFilter.css'

import { useId, useState } from 'react'

import {
    Button,
    Checkbox,
    Field,
    FieldDescription,
    FieldGroup,
    FieldLabel,
    Input,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Textarea,
} from '@posthog/quill'

import type { FilterEditorProps } from '../filterDefinition'
import {
    type VariableFilterConfig,
    type VariableSource,
    type VariableValueType,
    variableNameProblem,
} from './variableFilterSpec'

const SOURCE_LABELS: Record<VariableSource, string> = {
    custom: 'List of values',
    textbox: 'Text box',
    interval: 'Interval',
    query: 'Query',
}

const TEXT = 'text'
const VALUE_TYPE_LABELS: Record<VariableValueType | typeof TEXT, string> = {
    text: 'Text',
    number: 'Number',
    boolean: 'True or false',
}

const DEFAULT_INTERVALS = ['1m', '5m', '15m', '1h', '1d']

export type VariableEditorOptions = {
    /** The sources a person can pick. `query` needs the host to run options queries. */
    sources: VariableSource[]
    /** Describes the language of a `query` variable, such as "HogQL returning one column". */
    queryHint?: string
}

// One value per line, kept exactly as typed, so a saved value such as `east,west` or ` padded` survives an edit.
function splitList(text: string): string[] {
    return text === '' ? [] : text.split('\n')
}

/** Defines a variable, both when it is added and when its settings change. */
export function VariableEditor({
    filter,
    onSave,
    onCancel,
    others,
    sources,
    queryHint,
}: FilterEditorProps<VariableFilterConfig> & VariableEditorOptions): JSX.Element {
    const id = useId()
    const config = filter.config
    const [name, setName] = useState(config.name)
    const [label, setLabel] = useState(filter.label ?? '')
    const [source, setSource] = useState<VariableSource>(config.source)
    // oxlint-disable-next-line react-doctor/rerender-lazy-state-init
    const [options, setOptions] = useState((config.options ?? []).join('\n'))
    const [query, setQuery] = useState(config.query ?? '')
    const [multi, setMulti] = useState(!!config.multi)
    const [includeAll, setIncludeAll] = useState(!!config.includeAll)
    const [valueType, setValueType] = useState<VariableValueType | typeof TEXT>(config.valueType ?? TEXT)

    const hasOptions = source === 'custom' || source === 'interval'
    const choosable = source !== 'textbox'
    const listed = splitList(options)
    let disabledReason: string | undefined
    const nameProblem = variableNameProblem(name, others)
    if (nameProblem) {
        disabledReason = nameProblem
    } else if (hasOptions && listed.length === 0) {
        disabledReason = 'Add at least one value'
    } else if (source === 'query' && !query.trim()) {
        disabledReason = 'Write the options query'
    }

    const save = (): void => {
        const next: VariableFilterConfig = {
            name,
            source,
            ...(hasOptions ? { options: listed } : {}),
            ...(source === 'query' ? { query: query.trim() } : {}),
            ...(choosable && multi ? { multi: true } : {}),
            ...(choosable && includeAll ? { includeAll: true } : {}),
            ...(config.default ? { default: config.default } : {}),
            ...(valueType !== TEXT ? { valueType } : {}),
        }
        onSave({ label: label.trim() || name, config: next })
    }

    return (
        <form
            className="VariableFilter__form VariableFilter__editor"
            onSubmit={(event) => {
                event.preventDefault()
                if (!disabledReason) {
                    save()
                }
            }}
        >
            <FieldGroup className="VariableFilter__fields">
                <Field>
                    <FieldLabel htmlFor={`${id}-label`}>Label</FieldLabel>
                    <Input
                        id={`${id}-label`}
                        autoFocus
                        size="sm"
                        value={label}
                        placeholder={name || 'Service'}
                        onChange={(event) => setLabel(event.target.value)}
                    />
                </Field>
                <Field>
                    <FieldLabel htmlFor={`${id}-name`}>Name in queries</FieldLabel>
                    <Input
                        id={`${id}-name`}
                        size="sm"
                        className="VariableFilter__mono"
                        value={name}
                        placeholder="service"
                        onChange={(event) => setName(event.target.value)}
                    />
                    {nameProblem && name ? (
                        <span className="VariableFilter__error">{nameProblem}</span>
                    ) : (
                        <FieldDescription>
                            Use <code>{`{variables.${name || 'name'}}`}</code> in SQL
                        </FieldDescription>
                    )}
                </Field>
                <Field>
                    <FieldLabel>Values</FieldLabel>
                    <Select
                        items={sources.map((candidate) => ({ value: candidate, label: SOURCE_LABELS[candidate] }))}
                        value={source}
                        onValueChange={(next) => {
                            const picked = next as VariableSource
                            setSource(picked)
                            if (picked === 'interval' && !options) {
                                setOptions(DEFAULT_INTERVALS.join('\n'))
                            }
                        }}
                    >
                        <SelectTrigger size="sm">
                            <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                            {sources.map((candidate) => (
                                <SelectItem key={candidate} value={candidate}>
                                    {SOURCE_LABELS[candidate]}
                                </SelectItem>
                            ))}
                        </SelectContent>
                    </Select>
                    {hasOptions && (
                        <Textarea
                            id={`${id}-options`}
                            aria-label="Values, one per line"
                            value={options}
                            placeholder={'Chrome\nFirefox\nSafari'}
                            onChange={(event) => setOptions(event.target.value)}
                        />
                    )}
                    {source === 'query' && (
                        <>
                            <Textarea
                                id={`${id}-query`}
                                aria-label="Options query"
                                className="VariableFilter__query"
                                value={query}
                                onChange={(event) => setQuery(event.target.value)}
                            />
                            {queryHint && <FieldDescription>{queryHint}</FieldDescription>}
                        </>
                    )}
                </Field>
                <Field>
                    <FieldLabel>Type in SQL</FieldLabel>
                    <Select
                        items={Object.entries(VALUE_TYPE_LABELS).map(([value, label]) => ({ value, label }))}
                        value={valueType}
                        onValueChange={(next) => setValueType(next as VariableValueType | typeof TEXT)}
                    >
                        <SelectTrigger size="sm" data-attr="dashboard-v2-variable-value-type">
                            <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                            {Object.entries(VALUE_TYPE_LABELS).map(([value, label]) => (
                                <SelectItem key={value} value={value}>
                                    {label}
                                </SelectItem>
                            ))}
                        </SelectContent>
                    </Select>
                </Field>
                {choosable && (
                    <div className="VariableFilter__checks">
                        <Checkbox size="sm" checked={multi} onCheckedChange={setMulti}>
                            Pick several
                        </Checkbox>
                        <Checkbox size="sm" checked={includeAll} onCheckedChange={setIncludeAll}>
                            Offer All
                        </Checkbox>
                    </div>
                )}
            </FieldGroup>
            <div className="VariableFilter__actions">
                <Button size="sm" variant="outline" onClick={onCancel}>
                    Cancel
                </Button>
                <Button
                    size="sm"
                    variant="primary"
                    type="submit"
                    disabledReason={disabledReason}
                    data-attr="dashboard-v2-save-variable"
                >
                    Save
                </Button>
            </div>
        </form>
    )
}
