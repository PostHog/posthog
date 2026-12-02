import {
    Combobox,
    ComboboxChip,
    ComboboxChips,
    ComboboxChipsInput,
    ComboboxContent,
    ComboboxEmpty,
    ComboboxItem,
    ComboboxList,
    ComboboxValue,
    Spinner,
    useComboboxAnchor,
} from '@posthog/quill'

// Large organizations have thousands of members, so the list shows the top matches only.
const MAX_MEMBER_RESULTS = 100

export function QuillMemberSelectMultiple({
    options,
    value,
    loading,
    onChange,
    placeholder = 'Search for team members to add…',
    dataAttr = 'subscribed-users',
}: {
    options: { key: string; label: string }[]
    value: string[]
    loading: boolean
    onChange: (keys: string[]) => void
    placeholder?: string
    dataAttr?: string
}): JSX.Element {
    const labelsByKey = Object.fromEntries(options.map((option) => [option.key, option.label]))

    return (
        <Combobox<string, true>
            multiple
            autoHighlight
            items={options.map((option) => option.key)}
            limit={MAX_MEMBER_RESULTS}
            itemToStringLabel={(key: string) => labelsByKey[key] ?? key}
            value={value}
            onValueChange={(next: string[], eventDetails) => {
                // Escape with the list closed would clear every member, and some callers save on change.
                if (eventDetails.reason === 'escape-key') {
                    eventDetails.allowPropagation()
                    return
                }
                onChange(next ?? [])
            }}
        >
            <QuillMemberChips
                labelsByKey={labelsByKey}
                loading={loading}
                placeholder={placeholder}
                dataAttr={dataAttr}
            />
        </Combobox>
    )
}

function QuillMemberChips({
    labelsByKey,
    loading,
    placeholder,
    dataAttr,
}: {
    labelsByKey: Record<string, string>
    loading: boolean
    placeholder: string
    dataAttr: string
}): JSX.Element {
    const anchor = useComboboxAnchor()

    return (
        <>
            <ComboboxChips ref={anchor}>
                <ComboboxValue>
                    {(values: string[]) => (
                        <>
                            {values.map((key) => (
                                <ComboboxChip key={key} title={labelsByKey[key] ?? key}>
                                    <span className="ph-no-capture">{labelsByKey[key] ?? key}</span>
                                </ComboboxChip>
                            ))}
                            <ComboboxChipsInput placeholder={values.length ? '' : placeholder} data-attr={dataAttr} />
                        </>
                    )}
                </ComboboxValue>
            </ComboboxChips>
            <ComboboxContent anchor={anchor}>
                <ComboboxEmpty>
                    {loading ? (
                        <span className="flex items-center gap-2">
                            <Spinner />
                            Loading...
                        </span>
                    ) : (
                        'No matches'
                    )}
                </ComboboxEmpty>
                <ComboboxList>
                    {(key: string) => (
                        <ComboboxItem key={key} value={key}>
                            <span className="ph-no-capture">{labelsByKey[key] ?? key}</span>
                        </ComboboxItem>
                    )}
                </ComboboxList>
            </ComboboxContent>
        </>
    )
}
