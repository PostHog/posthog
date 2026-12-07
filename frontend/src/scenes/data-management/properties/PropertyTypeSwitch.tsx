import { LemonSegmentedButton, LemonSelect } from '@posthog/lemon-ui'

import { LemonSelectOption, LemonSelectOptionLeaf } from 'lib/lemon-ui/LemonSelect'

export interface PropertyTypeSwitchProps {
    type: string
    groupTypeIndex: number | null
    /** The `type::group_type_index` options the type select offers, such as `event::` and `group::0`. */
    options: LemonSelectOption<string>[]
    onSelect: (value: string) => void
}

/** Event, Person and Groups as one switch. With several group types, a select picks which one. */
export function PropertyTypeSwitch({ type, groupTypeIndex, options, onSelect }: PropertyTypeSwitchProps): JSX.Element {
    const groupOptions = options.filter(
        (option): option is LemonSelectOptionLeaf<string> => 'value' in option && option.value.startsWith('group::')
    )

    const selectType = (value: string): void => {
        // LemonSegmentedButton calls onChange for the active segment too, which would reset the chosen group type.
        if (value !== type) {
            onSelect(value === 'group' ? groupOptions[0].value : `${value}::`)
        }
    }

    return (
        <div className="flex items-center gap-2">
            <LemonSegmentedButton
                size="small"
                value={type === 'group' ? 'group' : type}
                onChange={selectType}
                options={[
                    { value: 'event', label: 'Event' },
                    { value: 'person', label: 'Person' },
                    ...(groupOptions.length > 0 ? [{ value: 'group', label: 'Groups' }] : []),
                ]}
                data-attr="property-type-switch"
            />
            {type === 'group' && groupOptions.length > 1 && (
                <LemonSelect
                    size="small"
                    options={groupOptions}
                    value={`group::${groupTypeIndex ?? ''}`}
                    onSelect={onSelect}
                    data-attr="property-group-type-select"
                />
            )}
        </div>
    )
}
