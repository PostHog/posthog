import clsx from 'clsx'
import posthog from 'posthog-js'
import { KeyboardEvent, useEffect, useMemo, useRef, useState } from 'react'
import { useDebouncedCallback } from 'use-debounce'

import { IconSearch } from '@posthog/icons'
import { LemonSnack, Popover } from '@posthog/lemon-ui'

import {
    FacetDefinition,
    FacetFilter,
    FacetQuery,
    FacetSuggestion,
    addFacetFilter,
    buildFacetSuggestions,
    completedFacetFilter,
    facetLabel,
    facetValueLabel,
    parseFacetQuery,
} from './facetQuery'

const TEXT_DEBOUNCE_MS = 300

export interface FacetSearchBarProps {
    facets: readonly FacetDefinition[]
    query: FacetQuery
    onChange: (query: FacetQuery) => void
    placeholder: string
    /** Names the table in the capture event, such as `messages`. */
    table: string
    'data-attr': string
}

function lastFragment(input: string): string {
    return /\s$/.test(input) ? '' : (input.match(/(?:-?[A-Za-z_]+:"[^"]*"?|\S+)$/)?.[0] ?? '')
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
    const committedText = useRef(query.text)

    const fragment = lastFragment(input)
    const suggestions = useMemo(
        () => buildFacetSuggestions(fragment, facets, query.filters),
        [fragment, facets, query.filters]
    )

    const commit = (filters: FacetFilter[], text: string): void => {
        committedText.current = text
        onChange({ filters, text })
        posthog.capture('messaging search bar filter changed', {
            table,
            filter_count: filters.length,
            filter_keys: [...new Set(filters.map((filter) => filter.key))],
            has_text: text.length > 0,
        })
    }
    const commitTextLater = useDebouncedCallback((text: string) => commit(query.filters, text), TEXT_DEBOUNCE_MS)

    // A query set from outside, such as a saved view or Back, replaces typing that hasn't been committed yet.
    useEffect(() => {
        if (query.text !== committedText.current) {
            commitTextLater.cancel()
            committedText.current = query.text
            setInput(query.text)
        }
    }, [query.text, commitTextLater])

    const withoutFragment = (): string => input.slice(0, input.length - fragment.length).trimEnd()

    const addChip = (filter: FacetFilter, remainingInput: string): void => {
        commitTextLater.cancel()
        const text = parseFacetQuery(remainingInput, facets).text
        setInput(remainingInput ? `${remainingInput} ` : '')
        setHighlightedIndex(-1)
        commit(addFacetFilter(query.filters, filter, facets), text)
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
            addChip({ key: suggestion.key, value: suggestion.value, negated: suggestion.negated }, withoutFragment())
        }
        inputRef.current?.focus()
    }

    const onInputChange = (next: string): void => {
        setInput(next)
        setOpen(true)
        setHighlightedIndex(-1)
        if (/\s$/.test(next)) {
            const completed = completedFacetFilter(lastFragment(next.trimEnd()), facets)
            if (completed) {
                addChip(completed, next.trimEnd().slice(0, -lastFragment(next.trimEnd()).length).trimEnd())
                return
            }
        }
        commitTextLater(parseFacetQuery(next, facets).text)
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
            const completed = fragment ? completedFacetFilter(fragment, facets) : null
            if (completed) {
                addChip(completed, withoutFragment())
            } else if (input.trim() || query.text) {
                commitTextLater.cancel()
                commit(query.filters, parseFacetQuery(input, facets).text)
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
                    data-attr={`${dataAttr}-input`}
                />
            </div>
        </Popover>
    )
}
