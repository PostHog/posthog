import { BindLogic, useActions, useValues } from 'kea'
import { memo, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'

import { LemonDropdown } from '@posthog/lemon-ui'

import { InfiniteSelectResults } from 'lib/components/TaxonomicFilter/InfiniteSelectResults'
import { TaxonomicFilterSearchInput } from 'lib/components/TaxonomicFilter/TaxonomicFilter'
import { taxonomicFilterLogic } from 'lib/components/TaxonomicFilter/taxonomicFilterLogic'
import {
    ExcludedProperties,
    TaxonomicFilterGroupType,
    TaxonomicFilterLogicProps,
} from 'lib/components/TaxonomicFilter/types'
import UniversalFilters from 'lib/components/UniversalFilters/UniversalFilters'
import { universalFiltersLogic } from 'lib/components/UniversalFilters/universalFiltersLogic'
import { isUniversalGroupFilterLike } from 'lib/components/UniversalFilters/utils'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { AnyPropertyFilter, PropertyFilterType, PropertyOperator, UniversalFiltersGroup } from '~/types'

import { QuillDropRuleFilterSearchPopover } from './QuillDropRuleFilterSearchPopover'

// Namespace prefix only — the real per-mount key is appended below so that two
// editors mounted simultaneously (e.g. during fast scene navigation) don't share
// universalFiltersLogic / taxonomicFilterLogic instances.
const ROOT_KEY_PREFIX = 'logs-drop-rule'
const LOG_TAXONOMIC_GROUP_TYPES = [
    TaxonomicFilterGroupType.Logs,
    TaxonomicFilterGroupType.LogResourceAttributes,
    TaxonomicFilterGroupType.LogAttributes,
]

export const DropRuleFilterEditor = memo(function DropRuleFilterEditor({
    filterGroup,
    onChange,
    logicKey,
    taxonomicGroupTypes = LOG_TAXONOMIC_GROUP_TYPES,
    operatorAllowlist,
    excludedProperties,
}: {
    filterGroup: UniversalFiltersGroup
    onChange: (group: UniversalFiltersGroup) => void
    /** Optional explicit key (e.g. `rule-${id}`); defaults to a per-mount React id. */
    logicKey?: string
    /** Property vocabulary offered. Defaults to the log one; span rules pass the span groups. */
    taxonomicGroupTypes?: TaxonomicFilterGroupType[]
    /** Operators offered on each chip. The first one is the default for a new chip. */
    operatorAllowlist?: PropertyOperator[]
    excludedProperties?: ExcludedProperties
}): JSX.Element {
    const fallback = useId()
    const rootKey = logicKey ?? `${ROOT_KEY_PREFIX}:${fallback}`
    return (
        <UniversalFilters
            rootKey={rootKey}
            group={filterGroup}
            taxonomicGroupTypes={taxonomicGroupTypes}
            onChange={onChange}
        >
            <div className="space-y-2">
                <DropRuleFilterSearch
                    logicKey={rootKey}
                    taxonomicGroupTypes={taxonomicGroupTypes}
                    defaultOperator={operatorAllowlist?.[0] ?? PropertyOperator.IContains}
                    excludedProperties={excludedProperties}
                />
                <DropRuleAppliedFilters operatorAllowlist={operatorAllowlist} />
            </div>
        </UniversalFilters>
    )
})

function DropRuleFilterSearch({
    logicKey,
    taxonomicGroupTypes,
    defaultOperator,
    excludedProperties,
}: {
    logicKey: string
    taxonomicGroupTypes: TaxonomicFilterGroupType[]
    defaultOperator: PropertyOperator
    excludedProperties?: ExcludedProperties
}): JSX.Element {
    const [visible, setVisible] = useState<boolean>(false)
    const { addGroupFilter, setGroupValues } = useActions(universalFiltersLogic)
    const { filterGroup } = useValues(universalFiltersLogic)
    const quillSurface = useQuillSurface()

    const searchInputRef = useRef<HTMLInputElement | null>(null)
    const floatingRef = useRef<HTMLDivElement | null>(null)
    const filterGroupRef = useRef(filterGroup)
    filterGroupRef.current = filterGroup

    const onClose = useCallback((): void => {
        searchInputRef.current?.blur()
        setVisible(false)
    }, [])

    const taxonomicFilterLogicProps: TaxonomicFilterLogicProps = useMemo(
        () => ({
            taxonomicFilterLogicKey: logicKey,
            taxonomicGroupTypes,
            excludedProperties,
            onChange: (taxonomicGroup, value, item) => {
                if (item.value === undefined) {
                    addGroupFilter(taxonomicGroup, value, item)
                    setVisible(false)
                    return
                }

                const newValues = [...filterGroupRef.current.values]
                const newPropertyFilter = {
                    key: item.key,
                    value: item.value,
                    operator: defaultOperator,
                    type: item.propertyFilterType,
                } as AnyPropertyFilter
                newValues.push(newPropertyFilter)
                setGroupValues(newValues)
                setVisible(false)
            },
            onEnter: () => {
                searchInputRef.current?.blur()
                setVisible(false)
            },
            autoSelectItem: true,
        }),
        [addGroupFilter, setGroupValues, logicKey, taxonomicGroupTypes, defaultOperator, excludedProperties]
    )

    const showDropdown = useCallback(() => setVisible(true), [])

    if (quillSurface) {
        return (
            <BindLogic logic={taxonomicFilterLogic} props={taxonomicFilterLogicProps}>
                <QuillDropRuleFilterSearchPopover
                    visible={visible}
                    taxonomicFilterLogicProps={taxonomicFilterLogicProps}
                    searchInputRef={searchInputRef}
                    onShow={showDropdown}
                    onClose={onClose}
                />
            </BindLogic>
        )
    }

    return (
        <BindLogic logic={taxonomicFilterLogic} props={taxonomicFilterLogicProps}>
            <LemonDropdown
                overlay={
                    <div className="w-[400px]">
                        <InfiniteSelectResults
                            focusInput={() => searchInputRef.current?.focus()}
                            taxonomicFilterLogicProps={taxonomicFilterLogicProps}
                            popupAnchorElement={floatingRef.current}
                        />
                    </div>
                }
                visible={visible}
                closeOnClickInside={false}
                floatingRef={floatingRef}
                onClickOutside={onClose}
            >
                <TaxonomicFilterSearchInput
                    onClick={showDropdown}
                    searchInputRef={searchInputRef}
                    onClose={onClose}
                    onChange={showDropdown}
                />
            </LemonDropdown>
        </BindLogic>
    )
}

function DropRuleAppliedFilters({
    operatorAllowlist,
}: {
    operatorAllowlist?: PropertyOperator[]
}): JSX.Element | null {
    const { filterGroup } = useValues(universalFiltersLogic)
    const { replaceGroupValue, removeGroupValue } = useActions(universalFiltersLogic)
    // Chips present on mount came from stored or seeded filters and already hold a complete
    // value, so they must stay closed — otherwise every seeded chip stacks an editing popover
    // over the form on first render. Only a chip that was just appended needs input, so track
    // growth rather than a mount-time count, which would stop opening new chips once one of
    // the seeded chips had been removed.
    const previousValueCount = useRef(filterGroup.values.length)
    const appendedIndex = filterGroup.values.length > previousValueCount.current ? filterGroup.values.length - 1 : -1
    useEffect(() => {
        previousValueCount.current = filterGroup.values.length
    })

    if (filterGroup.values.length === 0) {
        return null
    }

    return (
        <div className="flex gap-1 items-center flex-wrap">
            {filterGroup.values.map((filterOrGroup, index) => {
                return isUniversalGroupFilterLike(filterOrGroup) ? (
                    <UniversalFilters.Group index={index} key={index} group={filterOrGroup}>
                        <DropRuleAppliedFilters operatorAllowlist={operatorAllowlist} />
                    </UniversalFilters.Group>
                ) : (
                    <UniversalFilters.Value
                        key={index}
                        index={index}
                        filter={filterOrGroup}
                        onRemove={() => removeGroupValue(index)}
                        onChange={(value) => replaceGroupValue(index, value)}
                        operatorAllowlist={operatorAllowlist}
                        initiallyOpen={index === appendedIndex && filterOrGroup.type !== PropertyFilterType.HogQL}
                    />
                )
            })}
        </div>
    )
}
