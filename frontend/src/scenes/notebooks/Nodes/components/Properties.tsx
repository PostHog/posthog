import { IconPin, IconPinFilled } from '@posthog/icons'
import { LemonButton, LemonCheckbox, LemonInput } from '@posthog/lemon-ui'

import { PropertiesTable } from 'lib/components/PropertiesTable'
import { PropertyKeyInfo } from 'lib/components/PropertyKeyInfo'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { PropertyDefinitionType } from '~/types'

import { QuillProperties } from './QuillProperties'
import { usePropertiesFilter } from './usePropertiesFilter'

export interface PropertiesProps {
    properties: Record<string, any>
    pinnedProperties: string[]
    onPin: (propertyName: string) => void
    onUnpin: (propertyName: string) => void
    type: PropertyDefinitionType
}

export function Properties(props: PropertiesProps): JSX.Element | null {
    const { properties, pinnedProperties, onPin, onUnpin, type } = props
    const quillSurface = useQuillSurface()
    const filter = usePropertiesFilter(properties, pinnedProperties)

    if (quillSurface) {
        return <QuillProperties {...props} filter={filter} />
    }

    const {
        searchTerm,
        setSearchTerm,
        showPinnedOnly,
        setShowPinnedOnly,
        hideNullValues,
        setHideNullValues,
        filteredProperties,
        numProperties,
        totalProperties,
        emptyMessage,
        isFiltered,
    } = filter

    return (
        <div className="py-2 px-4 text-xs">
            <div className="flex items-center gap-2 mb-2">
                <LemonInput
                    type="search"
                    placeholder="Search properties..."
                    value={searchTerm}
                    onChange={setSearchTerm}
                    size="small"
                    className="flex-1"
                />
                <LemonCheckbox
                    checked={!hideNullValues}
                    onChange={(checked) => setHideNullValues(!checked)}
                    label="Show null"
                    size="small"
                />
                <LemonCheckbox checked={showPinnedOnly} onChange={setShowPinnedOnly} label="Pinned only" size="small" />
            </div>

            {numProperties === 0 ? (
                <div className="text-muted text-center py-2 text-xs">{emptyMessage}</div>
            ) : (
                <div>
                    {Object.entries(filteredProperties).map(([key, value], index) => {
                        const isPinned = pinnedProperties.includes(key)
                        const Icon = isPinned ? IconPinFilled : IconPin
                        const onClick = isPinned ? () => onUnpin(key) : () => onPin(key)
                        const isLast = index === numProperties - 1

                        return (
                            <div key={key} className="mb-1">
                                <div className="flex justify-between leading-4">
                                    <PropertyKeyInfo value={key} />
                                    <LemonButton noPadding size="small" icon={<Icon />} onClick={onClick} />
                                </div>
                                <div className={`${!isLast && 'border-b border-primary pb-1'}`}>
                                    <PropertiesTable
                                        properties={value}
                                        rootKey={key}
                                        type={type}
                                        embedded
                                        sortProperties={false}
                                        collapsible
                                    />
                                </div>
                            </div>
                        )
                    })}
                </div>
            )}

            {isFiltered && numProperties > 0 && (
                <div className="text-muted text-xs mt-1">
                    Showing {numProperties} of {totalProperties} properties
                </div>
            )}
        </div>
    )
}
