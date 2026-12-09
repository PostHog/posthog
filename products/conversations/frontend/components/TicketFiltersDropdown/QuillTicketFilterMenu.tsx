import { useActions, useMountedLogic, useValues } from 'kea'
import { useId } from 'react'

import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuSeparator,
    FilterCheckboxSubMenu,
    FilterClearItem,
    FilterMenuTrigger,
    FilterRadioSubMenu,
    FilterSearchSubMenu,
} from '@posthog/quill'

import { useTagPages } from 'lib/components/useTagPages'
import { VERIFIED_TAG_DESCRIPTION, VerifiedTagIcon } from 'lib/components/VerifiedTagIcon'

import { supportTicketsSceneLogic } from '../../scenes/tickets/supportTicketsSceneLogic'
import {
    type TicketChannel,
    type TicketSlaState,
    type TicketTagsMatch,
    aiTriageFilterOptions,
    channelOptions,
    priorityMultiselectOptions,
    slaOptions,
    statusMultiselectOptions,
} from '../../types'
import { memberAssigneeOption, roleAssigneeOption } from '../Assignee/assigneeOptions'
import { assigneeSelectLogic } from '../Assignee/assigneeSelectLogic'
import { type AssigneeFilterEntry, encodeAssigneeEntry } from '../Assignee/types'
import { useAppliedTicketFilters } from '../TicketAppliedFilters/appliedTicketFilters'

const TAG_MATCH_OPTIONS = [
    { value: 'any', label: 'Match any' },
    { value: 'all', label: 'Match all' },
] as const

function toFilterOptions<Value extends string>(
    options: readonly { key: Value; label: string }[]
): { value: Value; label: string }[] {
    return options.map((option) => ({ value: option.key, label: option.label }))
}

/** One tag filter, searching the project's tags a page at a time. */
function TagFilterSubMenu({
    label,
    allLabel,
    selected,
    onChange,
    dataAttr,
}: {
    label: string
    allLabel: string
    selected: string[]
    onChange: (tags: string[]) => void
    dataAttr: string
}): JSX.Element {
    const { tags, pageLoading, error, setOpen, setSearch, loadMore, retry } = useTagPages(useId())
    // A picked tag stays listed when the loaded page doesn't hold it, so it can be unpicked.
    const tagOptions = new Map(selected.map((tag) => [tag, { tag, is_verified: false }]))
    for (const option of tags) {
        tagOptions.set(option.tag, { tag: option.tag, is_verified: !!option.is_verified })
    }

    return (
        <FilterSearchSubMenu
            label={label}
            allLabel={allLabel}
            pluralNoun="tags"
            options={Array.from(tagOptions.values(), ({ tag, is_verified }) => ({
                value: tag,
                label: tag,
                icon: is_verified ? <VerifiedTagIcon quill /> : undefined,
                tooltip: is_verified ? VERIFIED_TAG_DESCRIPTION : undefined,
            }))}
            selected={selected}
            onChange={onChange}
            loading={pageLoading}
            error={error ?? undefined}
            onRetry={retry}
            onOpen={() => setOpen(true)}
            onClose={() => setOpen(false)}
            onSearchChange={setSearch}
            onScrollEnd={loadMore}
            searchPlaceholder="Search tags"
            emptyText="No tag matches"
            dataAttr={dataAttr}
        />
    )
}

/** The tickets list's filters in one quill menu, beside the search field. */
export function QuillTicketFilterMenu(): JSX.Element {
    const logic = useMountedLogic(supportTicketsSceneLogic)
    const {
        statusFilter,
        priorityFilter,
        channelFilter,
        slaFilter,
        aiTriageResultFilter,
        assigneeFilterEntries,
        tagsFilter,
        tagsMatch,
        tagsExcludeFilter,
        aiEnabled,
    } = useValues(logic)
    const {
        setStatusFilter,
        setPriorityFilter,
        setChannelFilter,
        setSlaFilter,
        setAiTriageResultFilter,
        setAssigneeFilter,
        setTagsFilter,
        setTagsMatch,
        setTagsExcludeFilter,
        resetFilters,
    } = useActions(logic)
    const { currentUserMember, otherFilteredMembers, roles } = useValues(assigneeSelectLogic)
    const { ensureAssigneeTypesLoaded } = useActions(assigneeSelectLogic)
    const active = useAppliedTicketFilters().length > 0

    const assigneeOptions = [
        { value: encodeAssigneeEntry('me'), entry: 'me' as AssigneeFilterEntry, label: 'Me' },
        { value: encodeAssigneeEntry('unassigned'), entry: 'unassigned' as AssigneeFilterEntry, label: 'Unassigned' },
        ...[
            ...roles.map(roleAssigneeOption),
            ...[currentUserMember, ...otherFilteredMembers].flatMap((member) =>
                member ? [memberAssigneeOption(member)] : []
            ),
        ].map((option) => ({ value: option.value, entry: option.assignee as AssigneeFilterEntry, label: option.name })),
    ]
    const entryByValue = new Map(assigneeOptions.map((option) => [option.value, option.entry]))

    return (
        <DropdownMenu>
            <FilterMenuTrigger active={active} dataAttr="ticket-filters-button" />
            <DropdownMenuContent align="start" className="min-w-64">
                <FilterCheckboxSubMenu
                    label="Status"
                    allLabel="All statuses"
                    pluralNoun="statuses"
                    options={toFilterOptions(statusMultiselectOptions)}
                    selected={statusFilter}
                    onChange={setStatusFilter}
                />
                <FilterCheckboxSubMenu
                    label="Priority"
                    allLabel="All priorities"
                    pluralNoun="priorities"
                    options={toFilterOptions(priorityMultiselectOptions)}
                    selected={priorityFilter}
                    onChange={setPriorityFilter}
                />
                <FilterRadioSubMenu<TicketChannel | 'all'>
                    label="Channel"
                    options={channelOptions}
                    value={channelFilter}
                    defaultValue="all"
                    onChange={setChannelFilter}
                />
                <FilterRadioSubMenu<TicketSlaState | 'all'>
                    label="SLA"
                    options={slaOptions}
                    value={slaFilter}
                    defaultValue="all"
                    onChange={setSlaFilter}
                />
                {aiEnabled ? (
                    <FilterCheckboxSubMenu
                        label="AI result"
                        allLabel="All results"
                        pluralNoun="results"
                        options={toFilterOptions(aiTriageFilterOptions)}
                        selected={aiTriageResultFilter}
                        onChange={setAiTriageResultFilter}
                    />
                ) : null}
                <FilterSearchSubMenu
                    label="Assignee"
                    allLabel="Anyone"
                    pluralNoun="assignees"
                    options={assigneeOptions.map(({ value, label }) => ({ value, label }))}
                    selected={assigneeFilterEntries.map(encodeAssigneeEntry)}
                    onChange={(values) => setAssigneeFilter(values.flatMap((value) => entryByValue.get(value) ?? []))}
                    onOpen={ensureAssigneeTypesLoaded}
                    searchPlaceholder="Search people and roles"
                    emptyText="No one matches"
                />
                <DropdownMenuSeparator />
                <TagFilterSubMenu
                    label="Include tags"
                    allLabel="Any tag"
                    selected={tagsFilter}
                    onChange={setTagsFilter}
                    dataAttr="tags-filter-input"
                />
                <FilterRadioSubMenu<TicketTagsMatch>
                    label="Tag match"
                    options={TAG_MATCH_OPTIONS}
                    value={tagsMatch}
                    defaultValue="any"
                    onChange={setTagsMatch}
                />
                <TagFilterSubMenu
                    label="Exclude tags"
                    allLabel="None"
                    selected={tagsExcludeFilter}
                    onChange={setTagsExcludeFilter}
                    dataAttr="tags-exclude-filter-input"
                />
                <FilterClearItem active={active} onClear={resetFilters} />
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
