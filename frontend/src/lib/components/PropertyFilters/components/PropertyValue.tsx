import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { IconRefresh } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'
import {
    AssigneeIconDisplay,
    AssigneeLabelDisplay,
    AssigneeResolver,
} from '@posthog/products-error-tracking/frontend/components/Assignee/AssigneeDisplay'
import { AssigneeSelect } from '@posthog/products-error-tracking/frontend/components/Assignee/AssigneeSelect'

import { DateFilter } from 'lib/components/DateFilter/DateFilter'
import { DurationPicker } from 'lib/components/DurationPicker/DurationPicker'
import { DistinctIdSelect } from 'lib/components/PropertyFilters/components/DistinctIdSelect'
import { GroupKeyFilterTooltip } from 'lib/components/PropertyFilters/components/GroupKeyFilterTooltip'
import { GroupKeySelect } from 'lib/components/PropertyFilters/components/GroupKeySelect'
import { PropertyFilterBetween } from 'lib/components/PropertyFilters/components/PropertyFilterBetween'
import { PropertyFilterDatePicker } from 'lib/components/PropertyFilters/components/PropertyFilterDatePicker'
import { propertyValueLogic } from 'lib/components/PropertyFilters/components/propertyValueLogic'
import { QuillPropertyValueSelect } from 'lib/components/PropertyFilters/components/QuillPropertyValueSelect'
import { isGroupCardFilterKey, propertyFilterTypeToPropertyDefinitionType } from 'lib/components/PropertyFilters/utils'
import { dayjs } from 'lib/dayjs'
import { IconErrorOutline } from 'lib/lemon-ui/icons'
import { LemonInputSelect } from 'lib/lemon-ui/LemonInputSelect/LemonInputSelect'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { formatDate } from 'lib/utils/datetime'
import {
    isOperatorBetween,
    isOperatorDate,
    isOperatorFlag,
    isOperatorMulti,
    isOperatorRegex,
} from 'lib/utils/operators'
import { toString } from 'lib/utils/strings'

import {
    PROPERTY_FILTER_TYPES_WITH_ALL_TIME_SUGGESTIONS,
    PROPERTY_FILTER_TYPES_WITH_TEMPORAL_SUGGESTIONS,
    PropValue,
    propertyDefinitionsModel,
} from '~/models/propertyDefinitionsModel'
import { ErrorTrackingIssueAssignee } from '~/queries/schema/schema-general'
import { GroupTypeIndex, PropertyFilterType, PropertyFilterValue, PropertyOperator, PropertyType } from '~/types'

export interface PropertyValueProps {
    propertyKey: string
    type: PropertyFilterType
    endpoint?: string // Endpoint to fetch options from
    placeholder?: string
    onSet: CallableFunction
    value?: PropertyFilterValue
    operator: PropertyOperator
    autoFocus?: boolean
    eventNames?: string[]
    addRelativeDateTimeOptions?: boolean
    inputClassName?: string
    groupTypeIndex?: GroupTypeIndex
    groupKeyNames?: Record<string, string>
    size?: 'xsmall' | 'small' | 'medium'
    editable?: boolean
    preloadValues?: boolean
    forceSingleSelect?: boolean
    validationError?: string | null
    showInlineValidationErrors?: boolean
    /**
     * Statically known value suggestions. When set, no values are fetched from the API,
     * which matters for properties whose values can't be sourced from the events table
     * (e.g. internal events, which are never ingested into ClickHouse).
     */
    staticValues?: PropValue[] | null
    /** Override the globally inferred type for a polymorphic property key. */
    propertyTypeOverride?: PropertyType
}

// A flag dependency matches a boolean result only when its value is the boolean itself. Evaluation compares
// the string "false" with variant keys, so it never matches a boolean flag. The input returns the typed text
// as a string when the user presses Enter before the true/false options load.
function toFlagDependencyValue<T>(value: T): T | boolean {
    if (value === 'true') {
        return true
    }
    if (value === 'false') {
        return false
    }
    return value
}

export function PropertyValue({
    propertyKey,
    type,
    endpoint = undefined,
    placeholder = undefined,
    onSet,
    value,
    operator,
    size,
    autoFocus = false,
    eventNames = [],
    addRelativeDateTimeOptions = false,
    inputClassName = undefined,
    groupTypeIndex = undefined,
    groupKeyNames,
    editable = true,
    preloadValues = false,
    forceSingleSelect = false,
    validationError = null,
    showInlineValidationErrors = false,
    staticValues = null,
    propertyTypeOverride,
}: PropertyValueProps): JSX.Element {
    const { formatPropertyValueForDisplay, describeProperty, options } = useValues(propertyDefinitionsModel)
    const { loadPropertyValues } = useActions(propertyDefinitionsModel)
    const propertyOptions = options[propertyKey]
    const isFlagDependencyProperty = type === PropertyFilterType.Flag
    const quillSurface = useQuillSurface()

    const isMultiSelect = forceSingleSelect ? false : operator && isOperatorMulti(operator)
    const isDateTimeProperty = operator && isOperatorDate(operator)
    const isBetweenProperty = operator && isOperatorBetween(operator)
    const propertyDefinitionType = propertyFilterTypeToPropertyDefinitionType(type)
    const { isRefreshing } = useValues(propertyValueLogic({ propertyKey, type: propertyDefinitionType }))

    const propertyType = propertyTypeOverride ?? describeProperty(propertyKey, propertyDefinitionType)
    const isDurationProperty = propertyKey && propertyType === PropertyType.Duration

    // Assignee values come from membersLogic/rolesLogic, not from the property values API
    const isAssigneeProperty = propertyKey && propertyType === PropertyType.Assignee

    const isNumericProperty = propertyKey && propertyType === PropertyType.Numeric
    const shouldRestrictToNumericInput = isNumericProperty && !isOperatorRegex(operator)

    const isGroupKeyProperty = propertyKey === '$group_key' && groupTypeIndex != null
    const isDistinctIdProperty = propertyKey === 'distinct_id' && type === PropertyFilterType.Person

    // A group property like `id` often holds the group key. We don't swap the
    // value editor (that would break filtering the property by an arbitrary
    // value), but we do decorate the value with a read-only group-info card so
    // the user can confirm a pasted id resolves to the right group. Display only
    // — it falls back to the plain value when the lookup isn't a real group key.
    const showGroupCardOnValue = isGroupCardFilterKey(propertyKey, type) && groupTypeIndex != null
    const groupCardTooltip = (groupKey: string): JSX.Element => (
        <GroupKeyFilterTooltip
            groupTypeIndex={groupTypeIndex as GroupTypeIndex}
            groupKey={groupKey}
            fallbackLabel={groupKey}
        />
    )

    // Semver input validation lives in featureFlagReleaseConditionsLogic's getPropertyValueError,
    // which gates saving feature flag release conditions. This generic component has no
    // equivalent check for its other callers (cohorts, insights, etc.).

    // we first load a set of suggested values when there is no user input yet to avoid
    // options jumping around as the user types, we keep the initially loaded options
    // in state and show those first, then any new options based on user input after
    const [initialSuggestedValues, setInitialSuggestedValues] = useState<{
        // The property these values were loaded for. The reset effect below runs after the render
        // that changes `propertyKey`, so a reader must compare the key to know they are stale.
        propertyKey: string
        set: Set<string>
        orderedKeys: string[]
    }>({ propertyKey, set: new Set(), orderedKeys: [] })
    const currentSearchInput = useRef<string>('')
    // Every value the suggestion list has offered for this property. A search replaces the
    // loaded values, but the dropdown can still show the older list, so a value the user
    // clicks is not always among the ones loaded now.
    const offeredValues = useRef<Set<string>>(new Set())

    const hasStaticValues = !!staticValues
    const load = useCallback(
        (newInput: string | undefined): void => {
            if (hasStaticValues) {
                return
            }
            currentSearchInput.current = newInput || ''
            loadPropertyValues({
                endpoint,
                type: propertyDefinitionType,
                newInput,
                propertyKey,
                eventNames,
                properties: [],
            })
        },
        [loadPropertyValues, endpoint, propertyDefinitionType, propertyKey, eventNames, hasStaticValues]
    )

    const setValue = (newValue: PropertyValueProps['value']): void => onSet(newValue)

    // preload values if preloadValues prop is set
    useEffect(() => {
        if (
            !isGroupKeyProperty &&
            !isDistinctIdProperty &&
            !isAssigneeProperty &&
            preloadValues &&
            propertyOptions?.status !== 'loading' &&
            propertyOptions?.status !== 'loaded'
        ) {
            load('')
        }
    }, [preloadValues, load, propertyOptions?.status, isGroupKeyProperty, isDistinctIdProperty, isAssigneeProperty])

    // load options when propertyKey changes, unless it's a date/time property (since those don't have options to load)
    useEffect(() => {
        if (
            !isGroupKeyProperty &&
            !isDistinctIdProperty &&
            !isAssigneeProperty &&
            !isDateTimeProperty &&
            propertyOptions?.status !== 'loading' &&
            propertyOptions?.status !== 'loaded'
        ) {
            load('')
        }
    }, [
        propertyKey,
        isDateTimeProperty,
        isGroupKeyProperty,
        isDistinctIdProperty,
        isAssigneeProperty,
        load,
        propertyOptions?.status,
    ])

    // set initial suggested values when options are loaded, but only if the response was for an
    // empty search (so we don't merge search-filtered results into the suggested set). We gate on
    // the model's recorded `searchInput` rather than the local ref because background polling
    // refreshes reuse the original request's search term — the local ref reflects the user's
    // current input, not the request that produced these results.
    useEffect(() => {
        if (
            propertyOptions?.status === 'loaded' &&
            propertyOptions?.values &&
            (propertyOptions?.searchInput ?? '') === ''
        ) {
            const newKeys = propertyOptions.values.map((v) => toString(v.name))
            setInitialSuggestedValues((prev) => {
                // Merge new keys into existing ones so that values already shown are never removed
                // from under the user's cursor when a background refresh arrives with a different list.
                // Values held for a different property are dropped instead of merged.
                const isSameProperty = prev.propertyKey === propertyKey
                const merged = isSameProperty ? [...prev.orderedKeys] : []
                const existingSet = new Set(merged)
                for (const key of newKeys) {
                    if (!existingSet.has(key)) {
                        merged.push(key)
                        existingSet.add(key)
                    }
                }
                return { propertyKey, set: existingSet, orderedKeys: merged }
            })
        }
    }, [propertyOptions?.status, propertyOptions?.values, propertyOptions?.searchInput, propertyKey])

    // reset the suggested and offered values when propertyKey changes
    useEffect(() => {
        setInitialSuggestedValues((prev) =>
            prev.propertyKey === propertyKey ? prev : { propertyKey, set: new Set(), orderedKeys: [] }
        )
        offeredValues.current = new Set()
    }, [propertyKey])

    // show suggested values first, then any other available options that aren't in the suggested list
    const displayOptions = useMemo(() => {
        if (staticValues) {
            return staticValues
        }
        const options = propertyOptions?.values || []
        // Stale values must not become options, because the offered set below would then keep
        // them and count them as suggestions of the new property.
        if (initialSuggestedValues.propertyKey !== propertyKey || initialSuggestedValues.set.size === 0) {
            return options
        }

        // map options by name
        const allOptionsMap = new Map<string, (typeof options)[0]>()
        for (const option of options) {
            allOptionsMap.set(toString(option.name), option)
        }

        const suggestedOptions: typeof options = []
        const otherOptions: typeof options = []

        // build suggested options in order of their name, and remove them from the all options map
        for (const key of initialSuggestedValues.orderedKeys) {
            const existingOption = allOptionsMap.get(key)
            if (existingOption) {
                suggestedOptions.push(existingOption)
                allOptionsMap.delete(key)
            } else {
                suggestedOptions.push({ name: key } as (typeof options)[0])
            }
        }

        // built other options from what's left in the all options map
        for (const option of allOptionsMap.values()) {
            otherOptions.push(option)
        }

        return [...suggestedOptions, ...otherOptions]
    }, [propertyOptions?.values, initialSuggestedValues, staticValues, propertyKey])

    useEffect(() => {
        for (const option of displayOptions) {
            offeredValues.current.add(toString(option.name))
        }
    }, [displayOptions, propertyKey])

    const onSearchTextChange = (newInput: string): void => {
        const trimmedInput = newInput.trim()
        if (trimmedInput !== currentSearchInput.current && !(operator && isOperatorFlag(operator))) {
            load(trimmedInput)
        }
    }

    if (isAssigneeProperty) {
        // Kludge: when switching between operators the value isn't always JSON
        const parseAssignee = (value: PropertyFilterValue): ErrorTrackingIssueAssignee | null => {
            try {
                return JSON.parse(value as string)
            } catch {
                return null
            }
        }

        const assignee = value ? parseAssignee(value) : null

        return editable ? (
            <AssigneeSelect assignee={assignee} onChange={(value) => setValue(JSON.stringify(value))}>
                {(displayAssignee) => (
                    <LemonButton fullWidth type="secondary" size={size}>
                        <AssigneeLabelDisplay assignee={displayAssignee} placeholder="Choose user" />
                    </LemonButton>
                )}
            </AssigneeSelect>
        ) : (
            <AssigneeResolver assignee={assignee}>
                {({ assignee }) => (
                    <>
                        <AssigneeIconDisplay assignee={assignee} />
                        <AssigneeLabelDisplay assignee={assignee} />
                    </>
                )}
            </AssigneeResolver>
        )
    }

    if (isGroupKeyProperty && editable) {
        return (
            <GroupKeySelect
                value={value ?? null}
                groupTypeIndex={groupTypeIndex}
                operator={operator}
                onChange={setValue}
                size={size}
                autoFocus={autoFocus}
                forceSingleSelect={forceSingleSelect}
            />
        )
    }

    if (isDistinctIdProperty && editable) {
        return (
            <DistinctIdSelect
                value={value ?? null}
                operator={operator}
                onChange={setValue}
                size={size}
                autoFocus={autoFocus}
                forceSingleSelect={forceSingleSelect}
            />
        )
    }

    const formattedValues = (value === null || value === undefined ? [] : Array.isArray(value) ? value : [value]).map(
        (label) => String(formatPropertyValueForDisplay(propertyKey, label, propertyDefinitionType, groupTypeIndex))
    )

    if (!editable) {
        if (isGroupKeyProperty && groupKeyNames) {
            const rawValues = (value === null || value === undefined ? [] : Array.isArray(value) ? value : [value]).map(
                String
            )
            const displayValues = rawValues.map((key) => groupKeyNames[key] || key)
            return <>{displayValues.join(' or ')}</>
        }
        return <>{formattedValues.join(' or ')}</>
    }

    if (isDurationProperty) {
        return <DurationPicker autoFocus={autoFocus} value={value as number} onChange={setValue} />
    }

    if (isBetweenProperty) {
        return <PropertyFilterBetween value={value ?? null} onSet={setValue} size={size} />
    }

    if (isDateTimeProperty) {
        if (!addRelativeDateTimeOptions || operator === PropertyOperator.IsDateExact) {
            return (
                <PropertyFilterDatePicker
                    autoFocus={autoFocus}
                    operator={operator}
                    value={value as string | number | null}
                    setValue={setValue}
                />
            )
        }

        return (
            <DateFilter
                dateFrom={String(value)}
                onChange={setValue}
                max={10000}
                isFixedDateMode
                allowFutureRelativeDateOptions
                dateOptions={[
                    {
                        key: 'Last 24 hours',
                        values: ['-24h'],
                        getFormattedDate: (date: dayjs.Dayjs): string => formatDate(date.subtract(24, 'h')),
                        defaultInterval: 'hour',
                    },
                    {
                        key: 'Last 7 days',
                        values: ['-7d'],
                        getFormattedDate: (date: dayjs.Dayjs): string => formatDate(date.subtract(7, 'd')),
                        defaultInterval: 'day',
                    },
                    {
                        key: 'Last 14 days',
                        values: ['-14d'],
                        getFormattedDate: (date: dayjs.Dayjs): string => formatDate(date.subtract(14, 'd')),
                        defaultInterval: 'day',
                    },
                ]}
                size="medium"
                makeLabel={(_, startOfRange) => (
                    <span className="hide-when-small">
                        Matches all values {operator === PropertyOperator.IsDateBefore ? 'before' : 'after'}{' '}
                        {startOfRange} if evaluated today.
                    </span>
                )}
            />
        )
    }

    function formatLabelContent(value: any): JSX.Element {
        const name = toString(value)
        if (name === '') {
            return <i>(empty string)</i>
        }
        if (isFlagDependencyProperty && typeof value === 'boolean') {
            return <code>{name}</code>
        }
        return <>{formatPropertyValueForDisplay(propertyKey, name, propertyDefinitionType, groupTypeIndex)}</>
    }

    // Disable comma splitting for user agent properties that contain commas in their values
    const isUserAgentProperty = ['$raw_user_agent', '$initial_raw_user_agent', '$user_agent'].includes(propertyKey)

    const suggestionsLabel = staticValues
        ? staticValues.length > 0
            ? 'Suggested values'
            : null
        : PROPERTY_FILTER_TYPES_WITH_TEMPORAL_SUGGESTIONS.includes(type)
          ? 'Suggested values (last 7 days)'
          : PROPERTY_FILTER_TYPES_WITH_ALL_TIME_SUGGESTIONS.includes(type)
            ? 'Suggested values'
            : null
    const refreshValues = (): void =>
        loadPropertyValues({
            endpoint,
            type: propertyDefinitionType,
            newInput: currentSearchInput.current || undefined,
            propertyKey,
            eventNames,
            properties: [],
            refresh: 'force_blocking',
        })
    const refreshDisabledReason =
        propertyOptions?.status === 'loading' ? 'Loading values…' : isRefreshing ? 'Refreshing values…' : undefined
    const titleNode = suggestionsLabel ? (
        <span className="flex justify-between items-center gap-4">
            {suggestionsLabel}
            {!staticValues && (
                <LemonButton
                    size="xsmall"
                    icon={<IconRefresh />}
                    tooltip="Refresh values"
                    disabledReason={refreshDisabledReason}
                    onClick={refreshValues}
                    noPadding
                />
            )}
        </span>
    ) : undefined

    const handleValuesChange = (nextVal: any[]): void => {
        // Trim whitespace so a stray leading/trailing space (common when pasting an ID)
        // doesn't silently break the filter — the snack display hides the space. Only
        // what the user just typed or pasted is trimmed: a suggested value, and one
        // already committed, can end in a space, and flag evaluation matches exactly.
        // Skip regex operators, where leading/trailing whitespace can be a meaningful
        // part of the pattern (e.g. `^ foo`, `bar $`).
        const trimmedVal = isOperatorRegex(operator)
            ? nextVal
            : nextVal.map((v) =>
                  typeof v === 'string' && !offeredValues.current.has(v) && !formattedValues.includes(v) ? v.trim() : v
              )
        const newValues = trimmedVal.filter((v) => !formattedValues.includes(String(v)))
        if (newValues.length > 0) {
            const availableValues = new Set(displayOptions.map((o) => toString(o.name)))
            const fromSuggestion = newValues.every((v) => availableValues.has(toString(v)))

            posthog.capture('property_value_selected', {
                property_key: propertyKey,
                property_type: type,
                from_suggestion: fromSuggestion,
                options_count: displayOptions.length,
                had_search_input: currentSearchInput.current !== '',
            })
        }
        // A loaded option keeps its own type, so a variant named "true" or "false" stays a string.
        const typedVal = isFlagDependencyProperty
            ? trimmedVal.map((v) => (displayOptions.some((o) => o.name === v) ? v : toFlagDependencyValue(v)))
            : trimmedVal
        isMultiSelect ? setValue(typedVal) : setValue(typedVal[0])
    }

    const allowCustomValues = staticValues ? true : (propertyOptions?.allowCustomValues ?? true)
    const valuesLoading = !staticValues && (propertyOptions?.status === 'loading' || isRefreshing)
    const restrictToNumbers = shouldRestrictToNumericInput
        ? (input: string) => {
              // Only allow numeric characters, decimal point, and +/- signs
              return input.replace(/[^0-9+\-.]/g, '')
          }
        : undefined
    const inlineValidationError = showInlineValidationErrors && validationError && (
        <div className="text-danger flex items-center gap-1 text-sm mt-1">
            <IconErrorOutline className="text-xl shrink-0" /> {validationError}
        </div>
    )

    if (quillSurface) {
        const optionValueByKey = new Map(displayOptions.map(({ name }) => [toString(name), name]))
        return (
            <div>
                <QuillPropertyValueSelect
                    className={inputClassName}
                    values={formattedValues}
                    multiple={!!isMultiSelect}
                    allowCustomValues={allowCustomValues}
                    loading={valuesLoading}
                    onChange={(keys) =>
                        handleValuesChange(
                            keys.map((key) => (optionValueByKey.has(key) ? optionValueByKey.get(key) : key))
                        )
                    }
                    onInputChange={onSearchTextChange}
                    inputTransform={restrictToNumbers}
                    splitOnComma={allowCustomValues && !!isMultiSelect && !isUserAgentProperty}
                    placeholder={placeholder}
                    invalid={!!validationError}
                    suggestionsLabel={suggestionsLabel}
                    onRefresh={staticValues ? undefined : refreshValues}
                    refreshDisabledReason={refreshDisabledReason}
                    valueTooltip={showGroupCardOnValue ? groupCardTooltip : undefined}
                    autoFocus={autoFocus}
                    options={displayOptions.map(({ name: _name }, index) => {
                        const name = toString(_name)
                        return {
                            key: name,
                            tooltip: showGroupCardOnValue ? groupCardTooltip(name) : undefined,
                            content: (
                                <span
                                    data-attr={'prop-val-' + index}
                                    className="ph-no-capture flex items-center gap-1.5"
                                >
                                    {formatLabelContent(isFlagDependencyProperty ? _name : name)}
                                </span>
                            ),
                        }
                    })}
                />
                {inlineValidationError}
            </div>
        )
    }

    return (
        <div>
            <LemonInputSelect
                className={inputClassName}
                data-attr="prop-val"
                autoFocus={autoFocus}
                loading={valuesLoading}
                value={formattedValues}
                mode={isMultiSelect ? 'multiple' : 'single'}
                singleValueAsSnack
                allowCustomValues={allowCustomValues}
                inputTransform={restrictToNumbers}
                onChange={handleValuesChange}
                onInputChange={onSearchTextChange}
                placeholder={placeholder}
                size={size}
                disableCommaSplitting={isUserAgentProperty}
                status={validationError ? 'danger' : 'default'}
                title={titleNode}
                popoverClassName="max-w-200"
                options={[
                    ...displayOptions.map(({ name: _name }, index) => {
                        const name = toString(_name)
                        return {
                            key: name,
                            label: name,
                            value: isFlagDependencyProperty ? _name : undefined, // Preserve original type for flags
                            tooltip: showGroupCardOnValue ? groupCardTooltip(name) : undefined,
                            labelComponent: (
                                <span
                                    key={name}
                                    data-attr={'prop-val-' + index}
                                    className="ph-no-capture flex items-center gap-1.5"
                                    title={name}
                                >
                                    {formatLabelContent(isFlagDependencyProperty ? _name : name)}
                                </span>
                            ),
                        }
                    }),
                    // A pasted group id is a custom value absent from the suggestions, so add
                    // an option for each selected value to carry the group-card tooltip on its snack.
                    ...(showGroupCardOnValue
                        ? formattedValues
                              .filter((v) => !displayOptions.some((o) => toString(o.name) === v))
                              .map((v) => ({ key: v, label: v, tooltip: groupCardTooltip(v) }))
                        : []),
                ]}
            />
            {inlineValidationError}
        </div>
    )
}
