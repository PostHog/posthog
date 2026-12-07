import clsx from 'clsx'
import posthog from 'posthog-js'
import { ClipboardEvent, KeyboardEvent, useEffect, useMemo, useRef, useState } from 'react'
import { useDebouncedCallback } from 'use-debounce'

import { IconSearch } from '@posthog/icons'
import { LemonSnack, Popover, lemonToast } from '@posthog/lemon-ui'

import {
    FacetDefinition,
    FacetFilter,
    FacetQuery,
    FacetSuggestion,
    MAX_FILTER_VALUE_LENGTH,
    addFacetFilter,
    buildFacetSuggestions,
    endsInsideQuote,
    facetLabel,
    facetValueLabel,
    hasOversizedFacetValue,
    parseFacetQuery,
    serializeFacetQuery,
} from './facetQuery'

const TEXT_DEBOUNCE_MS = 300

export interface FacetSearchBarProps {
    facets: readonly FacetDefinition[]
    query: FacetQuery
    onChange: (query: FacetQuery) => void
    placeholder: string
    table: string
    'data-attr': string
}

function lastFragment(input: string): string {
    return /\s$/.test(input) ? '' : (input.match(/(?:-?[A-Za-z_]+:"(?:[^"\\]|\\.)*"?|\S+)$/)?.[0] ?? '')
}

export function FacetSearchBar({
    facets,
    query,
    onChange,
    placeholder,
    table,
    'data-attr': dataAttr,
}: FacetSearchBarProps): JSX.Element {
    const [input, setInput] = useState(query.text)
    const [open, setOpen] = useState(false)
    const [highlightedIndex, setHighlightedIndex] = useState(-1)
    const containerRef = useRef<HTMLDivElement | null>(null)
    const inputRef = useRef<HTMLInputElement | null>(null)
    // The last query this bar committed or took from outside, so a change from outside can be told apart from its own.
    const committedQuery = useRef(serializeFacetQuery(query))

    const fragment = lastFragment(input)
    const suggestions = useMemo(
        () => buildFacetSuggestions(fragment, facets, query.filters),
        [fragment, facets, query.filters]
    )

    const commit = (filters: FacetFilter[], text: string): void => {
        committedQuery.current = serializeFacetQuery({ filters, text })
        onChange({ filters, text })
        posthog.capture('messaging search bar filter changed', {
            table,
            filter_count: filters.length,
            filter_keys: [...new Set(filters.map((filter) => filter.key))],
            has_text: text.length > 0,
        })
    }
    const commitTextLater = useDebouncedCallback((text: string) => commit(query.filters, text), TEXT_DEBOUNCE_MS)

    // A query set from outside, such as a saved view or Back, replaces typing that hasn't been committed yet. A view
    // with only filters keeps the same text, so the whole query tells it apart from this bar's own commit.
    const externalQuery = serializeFacetQuery(query)
    useEffect(() => {
        if (externalQuery !== committedQuery.current) {
            commitTextLater.cancel()
            committedQuery.current = externalQuery
            setInput(query.text)
        }
    }, [externalQuery, query.text, commitTextLater])

    const withoutFragment = (): string => input.slice(0, input.length - fragment.length).trimEnd()

    const commitInput = (raw: string, picked: FacetFilter[] = []): void => {
        commitTextLater.cancel()
        if (hasOversizedFacetValue(raw, facets)) {
            setInput(raw)
            lemonToast.warning(`A filter value can be up to ${MAX_FILTER_VALUE_LENGTH} characters long.`)
            return
        }
        const parsed = parseFacetQuery(raw, facets)
        const filters = [...parsed.filters, ...picked].reduce(
            (merged, filter) => addFacetFilter(merged, filter, facets),
            query.filters
        )
        if (parsed.filters.length > 0 || picked.length > 0) {
            setInput(parsed.text ? `${parsed.text} ` : '')
        }
        setHighlightedIndex(-1)
        commit(filters, parsed.text)
    }

    const removeChip = (index: number): void => {
        commitTextLater.cancel()
        commit(
            query.filters.filter((_, position) => position !== index),
            parseFacetQuery(input, facets).text
        )
    }

    const applySuggestion = (suggestion: FacetSuggestion): void => {
        if (suggestion.kind === 'key') {
            const prefix = withoutFragment()
            setInput(`${prefix ? `${prefix} ` : ''}${suggestion.negated ? '-' : ''}${suggestion.key}:`)
            setHighlightedIndex(-1)
            setOpen(true)
        } else {
            commitInput(withoutFragment(), [
                { key: suggestion.key, value: suggestion.value, negated: suggestion.negated },
            ])
        }
        inputRef.current?.focus()
    }

    const onInputChange = (next: string): void => {
        setInput(next)
        setOpen(true)
        setHighlightedIndex(-1)
        const completesFilters =
            parseFacetQuery(next, facets).filters.length > 0 || hasOversizedFacetValue(next, facets)
        if (/\s$/.test(next) && !endsInsideQuote(next) && completesFilters) {
            commitInput(next)
            return
        }
        commitTextLater(parseFacetQuery(next, facets).text)
    }

    const onPaste = (event: ClipboardEvent<HTMLInputElement>): void => {
        const { selectionStart, selectionEnd } = event.currentTarget
        const next = `${input.slice(0, selectionStart ?? input.length)}${event.clipboardData.getData('text')}${input.slice(selectionEnd ?? input.length)}`
        if (parseFacetQuery(next, facets).filters.length > 0 || hasOversizedFacetValue(next, facets)) {
            event.preventDefault()
            setOpen(false)
            commitInput(next)
        }
    }

    const onKeyDown = (event: KeyboardEvent<HTMLInputElement>): void => {
        const highlighted = suggestions[highlightedIndex]
        const atEnd = event.currentTarget.selectionStart === input.length
        if (event.key === 'ArrowDown') {
            event.preventDefault()
            setOpen(true)
            setHighlightedIndex((index) => Math.min(index + 1, suggestions.length - 1))
        } else if (event.key === 'ArrowUp') {
            event.preventDefault()
            setHighlightedIndex((index) => Math.max(index - 1, -1))
        } else if ((event.key === 'Tab' || (event.key === 'ArrowRight' && atEnd)) && fragment && suggestions.length) {
            event.preventDefault()
            applySuggestion(highlighted ?? suggestions[0])
        } else if (event.key === 'Enter') {
            event.preventDefault()
            if (highlighted) {
                applySuggestion(highlighted)
                return
            }
            if (input.trim() || query.text) {
                commitInput(input)
            }
            setOpen(false)
        } else if (event.key === 'Escape') {
            setOpen(false)
            setHighlightedIndex(-1)
        } else if (event.key === 'Backspace' && input === '' && query.filters.length > 0) {
            event.preventDefault()
            removeChip(query.filters.length - 1)
        }
    }

    return (
        <Popover
            visible={open && suggestions.length > 0}
            referenceElement={containerRef.current}
            onClickOutside={() => setOpen(false)}
            placement="bottom-start"
            matchWidth
            className="ph-no-capture"
            overlay={
                <ul className="m-0 flex list-none flex-col p-0" role="listbox" data-attr={`${dataAttr}-suggestions`}>
                    {suggestions.map((suggestion, index) => (
                        <li
                            key={`${suggestion.kind}-${suggestion.key}-${suggestion.kind === 'value' ? suggestion.value : ''}`}
                            role="option"
                            aria-selected={index === highlightedIndex}
                            className={clsx(
                                'flex cursor-pointer items-center gap-2 rounded px-2 py-1 text-sm',
                                index === highlightedIndex
                                    ? 'bg-fill-highlight-100'
                                    : 'hover:bg-fill-button-tertiary-hover'
                            )}
                            onMouseDown={(event) => {
                                event.preventDefault()
                                applySuggestion(suggestion)
                            }}
                            onMouseEnter={() => setHighlightedIndex(index)}
                        >
                            {suggestion.kind === 'key' ? (
                                <>
                                    <span className="font-mono text-xs">
                                        {suggestion.negated ? '-' : ''}
                                        {suggestion.key}:
                                    </span>
                                    <span className="text-secondary">
                                        {suggestion.negated
                                            ? `Leave out by ${suggestion.label.toLowerCase()}`
                                            : suggestion.label}
                                    </span>
                                </>
                            ) : (
                                <span className="min-w-0 truncate">
                                    {suggestion.negated ? 'Not ' : ''}
                                    {suggestion.label}
                                </span>
                            )}
                        </li>
                    ))}
                </ul>
            }
        >
            <div
                ref={containerRef}
                className="flex min-h-8 min-w-0 flex-1 flex-wrap items-center gap-1 rounded border bg-surface-primary px-2 py-1 focus-within:border-secondary"
                onClick={() => inputRef.current?.focus()}
                data-attr={dataAttr}
            >
                <IconSearch className="shrink-0 text-secondary" />
                {query.filters.map((filter, index) => (
                    <LemonSnack
                        key={`${filter.negated ? '-' : ''}${filter.key}:${filter.value}`}
                        className="ph-no-capture"
                        onClose={() => removeChip(index)}
                        data-attr={`${dataAttr}-chip`}
                    >
                        <span className={filter.negated ? 'line-through decoration-danger' : undefined}>
                            {facetLabel(facets, filter.key)}: {facetValueLabel(facets, filter)}
                        </span>
                    </LemonSnack>
                ))}
                <input
                    ref={inputRef}
                    className="ph-no-capture min-w-32 flex-1 border-none bg-transparent text-sm outline-none"
                    value={input}
                    placeholder={query.filters.length ? undefined : placeholder}
                    aria-label={placeholder}
                    aria-autocomplete="list"
                    onChange={(event) => onInputChange(event.target.value)}
                    onFocus={() => setOpen(true)}
                    onKeyDown={onKeyDown}
                    onPaste={onPaste}
                    data-attr={`${dataAttr}-input`}
                />
            </div>
        </Popover>
    )
}
