import { useId, useState } from 'react'

import {
    Button,
    Combobox,
    ComboboxChip,
    ComboboxChips,
    ComboboxChipsInput,
    ComboboxContent,
    ComboboxEmpty,
    ComboboxItem,
    ComboboxList,
    ComboboxValue,
    Skeleton,
    useComboboxAnchor,
} from '@posthog/quill'

import type { TagOption } from '../tagSelectLogic'
import { VERIFIED_TAG_DESCRIPTION, VerifiedTagIcon } from '../VerifiedTagIcon'

const SCROLL_END_THRESHOLD_PX = 64

type TagsComboboxProps = {
    /** Id of the text input, so a field label can point at it. */
    id?: string
    value: string[]
    onChange: (next: string[]) => void
    onOpen?: () => void
    onClose?: () => void
    onInputChange?: (input: string) => void
    loading?: boolean
    error?: string
    onRetry?: () => void
    /** Called when the list scrolls near its end, to load the next page. */
    onScrollEnd?: () => void
    loadingMore?: boolean
    options?: readonly (string | TagOption)[]
    placeholder?: string
    autoFocus?: boolean
    disabled?: boolean
    /** Disables the input and says why in a tooltip. */
    disabledReason?: React.ReactNode
    /** When true (default), typing a value not in options surfaces a "Create X" entry. */
    allowCustomValues?: boolean
    /** Label used in the "Create X" placeholder, e.g. "tag" → "Create new tag "foo"". */
    customValueNoun?: string
    /** When true, leaving the input adds the typed custom value, like `LemonInputSelect` does. */
    commitOnBlur?: boolean
    /** data-attr applied to the input */
    dataAttr?: string
    className?: string
}

/**
 * Multi-select tag/chip input on Quill's Combobox. Mirrors the storybook "Multiple" pattern.
 * Adds a synthetic "Create X" item when the typed input doesn't match any option — selecting it
 * commits the typed value via `onChange`.
 */
export function TagsCombobox(props: TagsComboboxProps): JSX.Element {
    return <TagsComboboxInner {...props} />
}

function TagsComboboxInner({
    id,
    value,
    onChange,
    onOpen,
    onClose,
    onInputChange,
    loading,
    error,
    onRetry,
    onScrollEnd,
    loadingMore,
    options = [],
    placeholder,
    autoFocus,
    disabled,
    disabledReason,
    allowCustomValues = true,
    customValueNoun = 'tag',
    commitOnBlur = false,
    dataAttr,
    className,
}: TagsComboboxProps): JSX.Element {
    const [inputValue, setInputValue] = useState('')
    const createPrefix = `__create__${useId()}:`
    const trimmed = inputValue.trim()
    const optionNames = options.map((option) => (typeof option === 'string' ? option : option.tag))
    const verifiedTags = new Set(
        options.flatMap((option) => (typeof option === 'string' || !option.is_verified ? [] : [option.tag]))
    )
    // While matches load, Enter would pick "Create" over an existing tag that hasn't arrived yet.
    // After a failed search, the Create row would hide the error and its retry.
    const showCreateItem =
        allowCustomValues &&
        !loading &&
        !error &&
        trimmed.length > 0 &&
        !value.includes(trimmed) &&
        !optionNames.includes(trimmed)

    // Synthetic items list: existing options + (optionally) the "Create X" sentinel at the bottom.
    const items = optionNames
    const createSentinel = `${createPrefix}${trimmed}`
    if (showCreateItem) {
        items.push(createSentinel)
    }

    const commitTypedValue = (): void => {
        if (commitOnBlur && showCreateItem) {
            onChange([...value, trimmed])
            setInputValue('')
        }
    }

    return (
        <Combobox
            multiple
            autoHighlight
            items={items}
            value={value}
            onValueChange={(next: string[], eventDetails) => {
                if (eventDetails.reason === 'escape-key') {
                    eventDetails.allowPropagation()
                    return
                }
                // Convert any sentinel selection into the real typed value, dedupe.
                const cleaned = (next ?? []).map((v) => (v === createSentinel ? trimmed : v))
                onChange(Array.from(new Set(cleaned)))
                setInputValue('')
            }}
            inputValue={inputValue}
            onInputValueChange={(v: string) => {
                setInputValue(v)
                onInputChange?.(v)
            }}
            onOpenChange={(open, eventDetails) => {
                if (open) {
                    onOpen?.()
                } else {
                    // A click outside clears the typed text before the input blurs, so commit it while closing.
                    if (eventDetails.reason === 'outside-press') {
                        commitTypedValue()
                    }
                    onClose?.()
                }
            }}
        >
            <TagsComboboxBody
                id={id}
                placeholder={placeholder}
                autoFocus={autoFocus}
                disabled={disabled}
                disabledReason={disabledReason}
                dataAttr={dataAttr}
                className={className}
                createSentinel={showCreateItem ? createSentinel : null}
                onInputBlur={commitTypedValue}
                customValueNoun={customValueNoun}
                trimmed={trimmed}
                loading={loading}
                error={error}
                onRetry={onRetry}
                onScrollEnd={onScrollEnd}
                loadingMore={loadingMore}
                verifiedTags={verifiedTags}
            />
        </Combobox>
    )
}

function TagsComboboxBody({
    id,
    placeholder,
    autoFocus,
    disabled,
    disabledReason,
    dataAttr,
    className,
    createSentinel,
    onInputBlur,
    customValueNoun,
    trimmed,
    loading,
    error,
    onRetry,
    onScrollEnd,
    loadingMore,
    verifiedTags,
}: {
    id?: string
    placeholder?: string
    autoFocus?: boolean
    disabled?: boolean
    disabledReason?: React.ReactNode
    dataAttr?: string
    className?: string
    createSentinel: string | null
    onInputBlur?: () => void
    customValueNoun: string
    trimmed: string
    loading?: boolean
    error?: string
    onRetry?: () => void
    onScrollEnd?: () => void
    loadingMore?: boolean
    verifiedTags: ReadonlySet<string>
}): JSX.Element {
    const anchor = useComboboxAnchor()
    return (
        <>
            <ComboboxChips ref={anchor} className={className} disabledReason={disabledReason}>
                <ComboboxValue>
                    {(values) => (
                        <>
                            {(values as string[])
                                .filter((v) => v !== createSentinel)
                                .map((v) => (
                                    <ComboboxChip key={v} title={v}>
                                        {v}
                                    </ComboboxChip>
                                ))}
                            <ComboboxChipsInput
                                id={id}
                                placeholder={placeholder}
                                autoFocus={autoFocus}
                                disabled={disabled}
                                data-attr={dataAttr}
                                onBlur={onInputBlur}
                            />
                        </>
                    )}
                </ComboboxValue>
            </ComboboxChips>
            <ComboboxContent anchor={anchor}>
                <ComboboxEmpty>
                    {error ? (
                        <span className="flex items-center justify-between gap-2">
                            {error}
                            {onRetry && (
                                <Button size="sm" variant="outline" onClick={onRetry}>
                                    Try again
                                </Button>
                            )}
                        </span>
                    ) : loading ? (
                        <div
                            role="status"
                            aria-label={`Loading ${customValueNoun}s`}
                            className="flex w-56 flex-col gap-2"
                        >
                            <Skeleton className="h-3 w-3/4" />
                            <Skeleton className="h-3 w-1/2" />
                            <Skeleton className="h-3 w-2/3" />
                        </div>
                    ) : trimmed ? (
                        `No matching ${customValueNoun}s`
                    ) : (
                        `No ${customValueNoun}s yet`
                    )}
                </ComboboxEmpty>
                <ComboboxList
                    onScroll={
                        onScrollEnd
                            ? (event) => {
                                  const list = event.currentTarget
                                  if (
                                      list.scrollHeight - list.scrollTop - list.clientHeight <
                                      SCROLL_END_THRESHOLD_PX
                                  ) {
                                      onScrollEnd()
                                  }
                              }
                            : undefined
                    }
                >
                    {(item: string) => {
                        if (item === createSentinel) {
                            return (
                                <ComboboxItem key={item} value={item}>
                                    Create new {customValueNoun} "{trimmed}"
                                </ComboboxItem>
                            )
                        }
                        const verified = verifiedTags.has(item)
                        return (
                            <ComboboxItem
                                key={item}
                                value={item}
                                title={item}
                                tooltip={verified ? VERIFIED_TAG_DESCRIPTION : undefined}
                            >
                                <span className="flex min-w-0 items-center gap-1">
                                    <span className="truncate">{item}</span>
                                    {verified && <VerifiedTagIcon quill />}
                                </span>
                            </ComboboxItem>
                        )
                    }}
                </ComboboxList>
                {loadingMore && (
                    <div
                        role="status"
                        aria-label={`Loading more ${customValueNoun}s`}
                        className="flex flex-col gap-2 p-2"
                    >
                        <Skeleton className="h-3 w-3/4" />
                        <Skeleton className="h-3 w-1/2" />
                    </div>
                )}
            </ComboboxContent>
        </>
    )
}
