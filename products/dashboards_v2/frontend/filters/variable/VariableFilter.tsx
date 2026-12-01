import './VariableFilter.css'

import { useEffect, useState } from 'react'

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

function summary(value: VariableFilterValue | undefined): string | undefined {
    if (!value) {
        return undefined
    }
    if (value.all) {
        return 'All'
    }
    return value.values.length > 0 ? summarizeValues(value.values) : undefined
}

export function VariableFilter(props: Props): JSX.Element {
    return props.filter.config.source === 'textbox' ? <VariableTextbox {...props} /> : <VariableChoice {...props} />
}

function useOptions(config: VariableFilterConfig, loadOptions?: VariableOptionsLoader): string[] {
    const [loaded, setLoaded] = useState<string[]>([])
    const { source } = config
    useEffect(() => {
        if (source !== 'query' || !loadOptions) {
            return
        }
        const controller = new AbortController()
        loadOptions(config, controller.signal).then(setLoaded, () => {
            if (!controller.signal.aborted) {
                setLoaded([])
            }
        })
        return () => controller.abort()
        // The options depend on the definition only, not on its object identity.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [loadOptions, JSON.stringify(config)])
    return source === 'query' ? loaded : (config.options ?? [])
}

function VariableChoice({ filter, value, onChange, defaultOpen, loadOptions, actions }: Props): JSX.Element {
    const { multi, includeAll, name } = filter.config
    const options = useOptions(filter.config, loadOptions)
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
        <DropdownMenu defaultOpen={defaultOpen}>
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
                    <div className="VariableFilter__options">
                        {choices.map((option) => (
                            <DropdownMenuCheckboxItem
                                key={option}
                                checked={picked.includes(option)}
                                onCheckedChange={(checked) => toggle(option, checked)}
                                closeOnClick={!multi}
                            >
                                {option}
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
