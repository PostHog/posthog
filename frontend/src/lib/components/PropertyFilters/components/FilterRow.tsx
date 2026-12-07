import './FilterRow.scss'

import clsx from 'clsx'
import React, { useState } from 'react'

import { IconPlus, IconPlusSmall, IconTrash, IconX } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { isValidPropertyFilter } from 'lib/components/PropertyFilters/utils'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { Popover } from 'lib/lemon-ui/Popover/Popover'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { PathCleaningFilter, PropertyFilterRow } from '~/types'

import { OperandTag } from './OperandTag'
import { PropertyFilterButton } from './PropertyFilterButton'
import { QuillFilterRowPopover } from './QuillFilterRowPopover'

interface FilterRowProps {
    header?: React.ReactNode
    onOpen?: () => void
    item: Record<string, any>
    index: number
    filters: PropertyFilterRow[] | PathCleaningFilter[]
    pageKey: string
    showConditionBadge?: boolean
    totalCount: number
    disablePopover?: boolean
    filterComponent: (onComplete: () => void) => JSX.Element
    label: string
    labelClassName?: string
    openOnInsert?: boolean
    onRemove: (index: number) => void
    showRemoveButton?: boolean
    orFiltering?: boolean
    errorMessage?: JSX.Element | null
    disabledReason?: string
    editable: boolean
    size?: 'xsmall' | 'small' | 'medium'
    suffix?: JSX.Element | null
}

export const FilterRow = React.memo(function FilterRow({
    item,
    onOpen,
    header,
    index,
    filters,
    pageKey,
    showConditionBadge,
    totalCount,
    disablePopover = false, // use bare PropertyFilter without popover
    openOnInsert = false,
    filterComponent,
    label,
    labelClassName = '',
    onRemove,
    showRemoveButton = true,
    orFiltering,
    errorMessage,
    disabledReason,
    editable,
    size = 'small',
    suffix,
}: FilterRowProps) {
    const [open, setOpen] = useState(() => openOnInsert)
    const quillSurface = useQuillSurface()

    const { key } = item
    const isValid = isValidPropertyFilter(item)

    const handleVisibleChange = (visible: boolean): void => {
        if (visible) {
            onOpen?.()
        }
        if (!visible && isValid && !item.key) {
            onRemove(index)
        }

        setOpen(visible)
    }

    return (
        <>
            <div
                className={clsx('property-filter-row flex items-center max-w-full', {
                    'flex-wrap gap-2': !!suffix,
                    'flex-nowrap deprecated-space-x-2': !suffix && !quillSurface,
                    // The quill popover adds focus guards beside its trigger; gap skips them, margins would shift the button.
                    'flex-nowrap gap-2': !suffix && quillSurface,
                    'grow sm:grow-0': isValid,
                    'grow-0': !isValid,
                    'wrap-filters': !disablePopover,
                    'property-filter-row--with-suffix': !!suffix,
                })}
                data-attr={'property-filter-' + index}
            >
                {disablePopover ? (
                    <>
                        {filterComponent(() => setOpen(false))}
                        {Object.keys(filters[index]).length > 0 && editable && showRemoveButton ? (
                            quillSurface ? (
                                <Button
                                    size="icon"
                                    aria-label="Remove filter"
                                    tooltip="Remove filter"
                                    onClick={() => onRemove(index)}
                                    className="ml-2"
                                >
                                    {orFiltering ? <IconTrash /> : <IconX />}
                                </Button>
                            ) : (
                                <LemonButton
                                    icon={orFiltering ? <IconTrash /> : <IconX />}
                                    onClick={() => onRemove(index)}
                                    size={size}
                                    className="ml-2"
                                    noPadding
                                />
                            )
                        ) : null}
                    </>
                ) : quillSurface ? (
                    isValid || !disabledReason ? (
                        <QuillFilterRowPopover
                            open={open}
                            onOpenChange={handleVisibleChange}
                            trigger={
                                isValid ? (
                                    (triggerProps) => (
                                        <PropertyFilterButton
                                            onClose={() => onRemove(index)}
                                            item={item}
                                            disabledReason={disabledReason}
                                            triggerProps={triggerProps}
                                        />
                                    )
                                ) : (
                                    <Button
                                        variant="outline"
                                        size={size === 'xsmall' ? 'xs' : undefined}
                                        className={clsx('new-prop-filter', labelClassName)}
                                        data-attr={'new-prop-filter-' + pageKey}
                                    >
                                        <IconPlus />
                                        {label}
                                    </Button>
                                )
                            }
                        >
                            {header}
                            {filterComponent(() => setOpen(false))}
                        </QuillFilterRowPopover>
                    ) : null
                ) : (
                    <Popover
                        className="filter-row-popover"
                        visible={open}
                        onClickOutside={() => handleVisibleChange(false)}
                        overlay={
                            <>
                                {header}
                                {filterComponent(() => setOpen(false))}
                            </>
                        }
                    >
                        {isValid ? (
                            <PropertyFilterButton
                                onClick={() => handleVisibleChange(!open)}
                                onClose={() => onRemove(index)}
                                item={item}
                                disabledReason={disabledReason}
                            />
                        ) : !disabledReason ? (
                            <LemonButton
                                onClick={() => handleVisibleChange(!open)}
                                className={clsx('new-prop-filter', labelClassName)}
                                data-attr={'new-prop-filter-' + pageKey}
                                type="secondary"
                                size={size}
                                icon={<IconPlusSmall />}
                                sideIcon={null}
                            >
                                {label}
                            </LemonButton>
                        ) : undefined}
                    </Popover>
                )}
                {key && showConditionBadge && index + 1 < totalCount && <OperandTag operand="and" />}
                {suffix}
            </div>
            {errorMessage}
        </>
    )
})
