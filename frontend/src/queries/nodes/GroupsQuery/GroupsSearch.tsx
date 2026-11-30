import { IconInfo } from '@posthog/icons'

import { QuillSearchInput } from 'lib/components/QuillSearchInput'
import { LemonInput } from 'lib/lemon-ui/LemonInput/LemonInput'
import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { useDebouncedQuery } from '~/queries/hooks/useDebouncedQuery'
import { GroupsQuery } from '~/queries/schema/schema-general'

interface GroupsSearchProps {
    query: GroupsQuery
    setQuery?: (query: GroupsQuery) => void
    groupTypeLabel?: string
}

export function GroupsSearch({ query, setQuery, groupTypeLabel = 'groups' }: GroupsSearchProps): JSX.Element {
    const { value, onChange } = useDebouncedQuery<GroupsQuery, string>(
        query,
        setQuery,
        (query) => query.search || '',
        (query, value) => ({ ...query, search: value })
    )
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        // The hint the Lemon field shows in a tooltip becomes the field's accessible name.
        return (
            <QuillSearchInput
                value={value}
                onChange={onChange}
                label="Search by name or identifier"
                placeholder={`Search for ${groupTypeLabel}`}
                dataAttr="groups-search"
                className="w-64 max-w-full"
                disabledReason={setQuery ? undefined : 'This list is read-only here.'}
            />
        )
    }

    return (
        <div className="flex items-center gap-2">
            <LemonInput
                type="search"
                value={value}
                placeholder={`Search for ${groupTypeLabel}`}
                data-attr="groups-search"
                disabled={!setQuery}
                onChange={onChange}
            />
            <Tooltip title="Search by name or identifier">
                <IconInfo className="text-2xl text-secondary shrink-0" />
            </Tooltip>
        </div>
    )
}
