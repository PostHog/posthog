import './ChartEditor.css'

import { useEffect, useId, useRef, useState } from 'react'
import { useDebouncedCallback } from 'use-debounce'

import {
    Accordion,
    Field,
    FieldDescription,
    FieldError,
    FieldGroup,
    FieldLabel,
    FieldTitle,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Textarea,
} from '@posthog/quill'

import { type PanelQuery, panelQuerySchema } from '../../../query/querySchema'
import type { PanelEditorProps } from '../../core/panelDefinition'
import { SaveOnBlurInput } from '../../core/SaveOnBlurField'
import { changeVizOption, changeVizType, vizOptionsOf } from '../chartConfigEdits'
import { DEFAULT_OPTION_GROUP, chartOptionFields, optionSections, withOption } from '../chartOptionFields'
import { type ChartConfig, type ChartTarget, chartTargets } from '../chartSpec'
import type { OptionValue, VizDefinition } from '../vizTypes'
import { ChartOptions } from './ChartOptions'
import { ChartTypePicker } from './ChartTypePicker'
import { EditorSection } from './EditorSection'
import { useShownFrames } from './useShownFrames'

export function ChartEditor({
    panel,
    setConfig,
    isNew,
    disabledReason,
    vizTypes,
}: PanelEditorProps<ChartConfig> & { vizTypes: VizDefinition[] }): JSX.Element {
    const { config } = panel
    const frames = useShownFrames(panel)
    const current = vizTypes.find((viz) => viz.type === config.viz.type)
    const options = vizOptionsOf(config)
    const targets = chartTargets(config)
    const fields = current ? chartOptionFields(current, options) : []
    const sections = optionSections(fields)
    const main = sections.find((section) => section.group === DEFAULT_OPTION_GROUP)
    const groups = sections.filter((section) => section !== main)
    const form = {
        values: options,
        editors: current?.optionEditors,
        accepts: (key: string, value: OptionValue | undefined): boolean =>
            !!current?.optionsSchema.safeParse(withOption(options, key, value)).success,
        onChange: (key: string, value: OptionValue | undefined): void =>
            changeVizOption(config, key, value, 'editor', setConfig),
    }
    return (
        <Accordion multiple defaultValue={isNew ? ['query', 'chart-type'] : undefined} className="ChartEditor w-auto">
            <EditorSection value="query" title={targets.length > 1 ? 'Queries' : 'Query'}>
                {targets.map((target, index) => (
                    <QueryField
                        key={target.refId}
                        label={targets.length > 1 ? target.refId : undefined}
                        target={target}
                        disabledReason={disabledReason ?? null}
                        onChange={(patch) => setConfig(withTarget(config, index, patch))}
                    />
                ))}
            </EditorSection>
            <EditorSection value="chart-type" title="Chart type" summary={current?.label}>
                <ChartTypePicker
                    vizTypes={vizTypes}
                    current={config.viz.type}
                    frames={frames}
                    options={config.viz.options}
                    onPick={(viz) => changeVizType(config, viz, 'editor', setConfig)}
                />
            </EditorSection>
            <EditorSection value="display-options" title={DEFAULT_OPTION_GROUP}>
                {fields.length === 0 && (
                    <p className="ChartEditor__note">This chart type has no options to change here.</p>
                )}
                {main && <ChartOptions fields={main.fields} {...form} />}
                {groups.length > 0 && (
                    <Accordion multiple className="ChartEditor__groups">
                        {groups.map(({ group, fields: grouped }) => (
                            <EditorSection
                                key={group}
                                nested
                                value={group.toLowerCase().replace(/\s+/g, '-')}
                                title={group}
                            >
                                <ChartOptions fields={grouped} {...form} />
                            </EditorSection>
                        ))}
                    </Accordion>
                )}
            </EditorSection>
        </Accordion>
    )
}

function withTarget(config: ChartConfig, index: number, patch: Partial<ChartTarget>): ChartConfig {
    const targets = chartTargets(config).map((target, i) => (i === index ? { ...target, ...patch } : target))
    // A chart with one query keeps the short `query` form until a legend needs the longer one.
    if (!config.targets && targets.length === 1 && targets[0].legend === undefined) {
        return { ...config, query: targets[0].query }
    }
    const longForm: ChartConfig = { ...config, targets }
    delete longForm.query
    return longForm
}

const TEXT_LANGUAGES = [
    { value: 'hogql', label: 'HogQL' },
    { value: 'promql', label: 'PromQL' },
    { value: 'logql', label: 'LogQL' },
]
const SAVE_AFTER_MS = 500

function textQuery(language: string, text: string): PanelQuery | null {
    const parsed = panelQuerySchema.safeParse({ language, query: text })
    return parsed.success ? parsed.data : null
}

/** Text queries save after a pause in typing. Insight queries are shown, not edited, here. */
function QueryField({
    label,
    target,
    disabledReason,
    onChange,
}: {
    label?: string
    target: ChartTarget
    disabledReason: string | null
    onChange: (patch: Partial<ChartTarget>) => void
}): JSX.Element {
    const { query } = target
    const text = typeof query.query === 'string' ? query.query : null
    const [draft, setDraft] = useState(text ?? '')
    const lastSaved = useRef(text)
    const save = useDebouncedCallback((value: string) => {
        const next = textQuery(query.language, value)
        if (next && value !== lastSaved.current) {
            lastSaved.current = value
            onChange({ query: next })
        }
    }, SAVE_AFTER_MS)
    useEffect(() => () => save.flush(), [save])
    // An outside change, such as an undo, replaces the draft and drops a pending save, so typing can't undo the undo.
    if (text !== lastSaved.current) {
        lastSaved.current = text
        save.cancel()
        if (text !== null && text !== draft) {
            setDraft(text)
        }
    }
    const valid = text !== null && !!textQuery(query.language, draft)

    const id = useId()
    return (
        <FieldGroup className="ChartEditor__query">
            {label && <FieldTitle>Query {label}</FieldTitle>}
            {text === null ? (
                <Field>
                    <FieldLabel>Insight query</FieldLabel>
                    <pre className="ChartEditor__query-json ph-replay-block ph-no-capture">
                        {JSON.stringify(query.query, null, 2)}
                    </pre>
                    <FieldDescription>Edit this query in the insight it came from.</FieldDescription>
                </Field>
            ) : (
                <>
                    <Field orientation="horizontal">
                        <FieldLabel htmlFor={`${id}-language`}>Language</FieldLabel>
                        <Select
                            items={TEXT_LANGUAGES}
                            value={query.language}
                            onValueChange={(language) => {
                                const next = language && textQuery(language, draft)
                                if (next) {
                                    onChange({ query: next })
                                }
                            }}
                        >
                            <SelectTrigger
                                id={`${id}-language`}
                                disabled={!!disabledReason}
                                size="sm"
                                data-attr="dashboard-v2-chart-editor-query-language"
                            >
                                <SelectValue />
                            </SelectTrigger>
                            <SelectContent>
                                {TEXT_LANGUAGES.map(({ value, label }) => (
                                    <SelectItem key={value} value={value}>
                                        {label}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                    </Field>
                    <Field data-invalid={!valid || undefined}>
                        <FieldLabel htmlFor={`${id}-query`}>Query</FieldLabel>
                        <Textarea
                            id={`${id}-query`}
                            value={draft}
                            disabledReason={disabledReason}
                            spellCheck={false}
                            aria-invalid={!valid || undefined}
                            data-attr="dashboard-v2-chart-editor-query"
                            className="ChartEditor__query-text ph-no-capture"
                            onChange={(event) => {
                                setDraft(event.target.value)
                                save(event.target.value)
                            }}
                        />
                        {valid ? (
                            <FieldDescription>The chart updates as you type.</FieldDescription>
                        ) : (
                            <FieldError>Enter a query to save it.</FieldError>
                        )}
                    </Field>
                </>
            )}
            <Field>
                <FieldLabel htmlFor={`${id}-legend`}>Series name</FieldLabel>
                <SaveOnBlurInput
                    id={`${id}-legend`}
                    size="sm"
                    value={target.legend}
                    maxLength={1000}
                    placeholder="Name from the query"
                    disabledReason={disabledReason}
                    data-attr="dashboard-v2-chart-editor-query-legend"
                    onSave={(legend) => onChange({ legend: legend || undefined })}
                />
                <FieldDescription>
                    Optional. Put a label in double braces to use its value, such as {'{{$browser}}'}.
                </FieldDescription>
            </Field>
        </FieldGroup>
    )
}
