import './VariableFilter.css'

import { type ReactNode, useEffect, useState } from 'react'

import {
    Button,
    DropdownMenu,
    DropdownMenuCheckboxItem,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
    Input,
    Popover,
    PopoverContent,
    PopoverTrigger,
} from '@posthog/quill'

import { FilterActionButtons } from '../bar/FilterActionButtons'
import { FilterActionMenuItems } from '../bar/FilterActionMenuItems'
import { FilterPillContent } from '../bar/FilterPillContent'
import { type FilterControlProps, summarizeValues } from '../filterDefinition'
import { type VariableFilterConfig, type VariableFilterValue, clearedVariableValue } from './variableFilterSpec'

/** Runs a `query` variable's options query. The host decides the language, so the primitive never fetches itself. */
export type VariableOptionsLoader = (config: VariableFilterConfig, signal: AbortSignal) => Promise<string[]>

type Props = FilterControlProps<VariableFilterConfig, VariableFilterValue> & { loadOptions?: VariableOptionsLoader }

function summary(value: VariableFilterValue | undefined): ReactNode {
    if (!value) {
        return undefined
    }
    if (value.all) {
        return 'All'
    }
    // Values can be customer data, such as emails, so replay and autocapture leave them out.
    return value.values.length > 0 ? <span className="ph-no-capture">{summarizeValues(value.values)}</span> : undefined
}

export function VariableFilter(props: Props): JSX.Element {
    return props.filter.config.source === 'textbox' ? <VariableTextbox {...props} /> : <VariableChoice {...props} />
}

type LoadedOptions = { options: string[]; failed: boolean; loading: boolean; retry: () => void }

/** A `query` variable's options load only while its menu is open, so a hidden filter bar runs no queries. */
function useOptions(config: VariableFilterConfig, open: boolean, loadOptions?: VariableOptionsLoader): LoadedOptions {
    const [loaded, setLoaded] = useState<string[]>([])
    const [failed, setFailed] = useState(false)
    const [loading, setLoading] = useState(false)
    const [attempt, setAttempt] = useState(0)
    const { source } = config
    useEffect(() => {
        if (source !== 'query' || !loadOptions || !open) {
            return
        }
        const controller = new AbortController()
        setFailed(false)
        setLoading(true)
        loadOptions(config, controller.signal).then(
            (options) => {
                setLoaded(options)
                setLoading(false)
            },
            () => {
                if (!controller.signal.aborted) {
                    setFailed(true)
                    setLoading(false)
                }
            }
        )
        return () => controller.abort()
        // The options depend on the definition only, not on its object identity.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [loadOptions, open, attempt, JSON.stringify(config)])
    const retry = (): void => setAttempt((count) => count + 1)
    return source === 'query'
        ? { options: loaded, failed, loading, retry }
        : { options: config.options ?? [], failed: false, loading: false, retry }
}

function VariableChoice({ filter, value, onChange, defaultOpen, loadOptions, actions }: Props): JSX.Element {
    const { multi, includeAll, name } = filter.config
    const [open, setOpen] = useState(!!defaultOpen)
    const { options, failed, loading, retry } = useOptions(filter.config, open, loadOptions)
    const picked = value?.all ? [] : (value?.values ?? [])
    // A value picked before its option went away still shows, so it can be cleared.
    const choices = [...new Set([...options, ...picked])]
    const toggle = (option: string, checked: boolean): void => {
        if (!multi) {
            onChange(checked ? { values: [option] } : clearedVariableValue(filter.config))
            return
        }
        const next = checked ? [...picked, option] : picked.filter((item) => item !== option)
        onChange(next.length > 0 ? { values: next } : clearedVariableValue(filter.config))
    }
    return (
        <DropdownMenu open={open} onOpenChange={setOpen}>
            <DropdownMenuTrigger
                render={<Button size="sm" variant="outline" data-attr="dashboard-v2-filter-variable" />}
            >
                <FilterPillContent label={filter.label ?? name} summary={summary(value)} />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start" className="VariableFilter__menu">
                <DropdownMenuGroup>
                    {includeAll && (
                        <>
                            <DropdownMenuCheckboxItem
                                checked={!!value?.all}
                                onCheckedChange={(checked) =>
                                    onChange(checked ? { values: [], all: true } : clearedVariableValue(filter.config))
                                }
                            >
                                All
                            </DropdownMenuCheckboxItem>
                            <DropdownMenuSeparator />
                        </>
                    )}
                    {failed && (
                        <div className="VariableFilter__load-error">
                            <span>Couldn't load the values.</span>
                            <Button size="sm" variant="outline" onClick={retry}>
                                Try again
                            </Button>
                        </div>
                    )}
                    {loading && choices.length === 0 && <span className="VariableFilter__status">Loading values…</span>}
                    {!failed && !loading && choices.length === 0 && (
                        <span className="VariableFilter__status">No values</span>
                    )}
                    <div className="VariableFilter__options">
                        {choices.map((option) => (
                            <DropdownMenuCheckboxItem
                                key={option}
                                checked={picked.includes(option)}
                                onCheckedChange={(checked) => toggle(option, checked)}
                                closeOnClick={!multi}
                            >
                                <span className="ph-no-capture">{option}</span>
                            </DropdownMenuCheckboxItem>
                        ))}
                    </div>
                </DropdownMenuGroup>
                <FilterActionMenuItems actions={actions} />
            </DropdownMenuContent>
        </DropdownMenu>
    )
}

function VariableTextbox({ filter, value, onChange, defaultOpen, actions }: Props): JSX.Element {
    const label = filter.label ?? filter.config.name
    const [open, setOpen] = useState(!!defaultOpen)
    const [draft, setDraft] = useState(value?.values[0] ?? '')
    return (
        <Popover
            open={open}
            onOpenChange={(next) => {
                setOpen(next)
                if (next) {
                    setDraft(value?.values[0] ?? '')
                }
            }}
        >
            <PopoverTrigger render={<Button size="sm" variant="outline" data-attr="dashboard-v2-filter-variable" />}>
                <FilterPillContent label={label} summary={summary(value)} />
            </PopoverTrigger>
            <PopoverContent align="start" className="VariableFilter__popover">
                <form
                    className="VariableFilter__form"
                    onSubmit={(event) => {
                        event.preventDefault()
                        onChange(draft === '' ? clearedVariableValue(filter.config) : { values: [draft] })
                        setOpen(false)
                    }}
                >
                    <Input
                        autoFocus
                        size="sm"
                        value={draft}
                        aria-label={label}
                        onChange={(event) => setDraft(event.target.value)}
                    />
                    <div className="VariableFilter__actions">
                        <FilterActionButtons actions={actions} onClose={() => setOpen(false)} />
                        <Button
                            size="sm"
                            variant="primary"
                            type="submit"
                            data-attr="dashboard-v2-filter-variable-apply"
                        >
                            Apply
                        </Button>
                    </div>
                </form>
            </PopoverContent>
        </Popover>
    )
}
