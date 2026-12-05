import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { IconChevronDown, IconSearch } from '@posthog/icons'
import { LemonButton, LemonCheckbox, LemonDropdown, LemonInput } from '@posthog/lemon-ui'

import type { MessagingFilterOptionApi } from 'products/workflows/frontend/generated/api.schemas'

import { KIND_LABELS } from './messagingMetrics'
import { messagingOverviewLogic, selectionLimitReason } from './messagingOverviewLogic'

const OPTIONS_PAGE_SIZE = 100

const PRESETS: { label: string; matches: (option: MessagingFilterOptionApi) => boolean }[] = [
    { label: 'Workflows', matches: (option) => option.kind === 'workflow' },
    { label: 'Broadcasts', matches: (option) => option.kind === 'broadcast' },
    { label: 'Transactional', matches: (option) => option.kind === 'transactional' },
    { label: 'Email', matches: (option) => option.channels.includes('email') },
    { label: 'Push', matches: (option) => option.channels.includes('push') },
]

export function MessagingMessageFilter({ options }: { options: MessagingFilterOptionApi[] }): JSX.Element {
    const { params } = useValues(messagingOverviewLogic)
    const { setWorkflowIds } = useActions(messagingOverviewLogic)
    const [search, setSearch] = useState('')
    const [shownCount, setShownCount] = useState(OPTIONS_PAGE_SIZE)
    const optionIds = options.map((option) => option.workflow_id)
    const listed = new Set(optionIds)
    const selected = new Set(params.workflowIds ? params.workflowIds.filter((id) => listed.has(id)) : optionIds)
    const allSelected = params.workflowIds === null
    const query = search.trim().toLowerCase()
    const matches = options.filter((option) => option.name.toLowerCase().includes(query))
    const shown = matches.slice(0, shownCount)

    const toggle = (workflowId: string, checked: boolean): void => {
        const next = new Set(selected)
        if (checked) {
            next.add(workflowId)
        } else {
            next.delete(workflowId)
        }
        setWorkflowIds(next.size === options.length ? null : optionIds.filter((id) => next.has(id)))
    }

    const label = allSelected ? `All (${options.length})` : `${selected.size} of ${options.length}`

    return (
        <LemonDropdown
            closeOnClickInside={false}
            placement="bottom-start"
            overlay={
                <div className="flex w-96 max-w-full flex-col gap-2 p-2">
                    <LemonInput
                        type="search"
                        size="small"
                        prefix={<IconSearch />}
                        placeholder="Search messages"
                        value={search}
                        onChange={(value) => {
                            setSearch(value)
                            setShownCount(OPTIONS_PAGE_SIZE)
                        }}
                        autoFocus
                    />
                    <div className="flex flex-wrap gap-1">
                        <LemonButton
                            size="xsmall"
                            type="secondary"
                            active={allSelected}
                            onClick={() => setWorkflowIds(null)}
                            data-attr="messaging-overview-message-filter-all"
                        >
                            All
                        </LemonButton>
                        {PRESETS.map((preset) => {
                            const ids = options.filter(preset.matches).map((option) => option.workflow_id)
                            return (
                                <LemonButton
                                    key={preset.label}
                                    size="xsmall"
                                    type="secondary"
                                    disabledReason={
                                        ids.length === 0
                                            ? `No ${preset.label.toLowerCase()} messages`
                                            : selectionLimitReason(ids.length, options.length)
                                    }
                                    onClick={() => setWorkflowIds(ids.length === options.length ? null : ids)}
                                    data-attr={`messaging-overview-message-filter-${preset.label.toLowerCase()}`}
                                >
                                    {preset.label}
                                </LemonButton>
                            )
                        })}
                    </div>
                    <ul
                        className="m-0 flex max-h-80 list-none flex-col gap-1 overflow-y-auto p-0"
                        data-attr="messaging-overview-message-filter-options"
                    >
                        {shown.map((option) => (
                            <li key={option.workflow_id}>
                                <LemonCheckbox
                                    fullWidth
                                    labelClassName="min-w-0 [&>span]:min-w-0 [&>span]:flex-1"
                                    checked={selected.has(option.workflow_id)}
                                    onChange={(checked) => toggle(option.workflow_id, checked)}
                                    disabledReason={
                                        selected.size === 1 && selected.has(option.workflow_id)
                                            ? 'Keep at least one message selected'
                                            : (selectionLimitReason(
                                                  selected.size + (selected.has(option.workflow_id) ? -1 : 1),
                                                  options.length
                                              ) ?? undefined)
                                    }
                                    label={
                                        <span className="flex min-w-0 flex-1 items-baseline gap-2">
                                            <span className="truncate">{option.name}</span>
                                            <span className="shrink-0 text-xs text-tertiary">
                                                {KIND_LABELS[option.kind]}
                                            </span>
                                        </span>
                                    }
                                />
                            </li>
                        ))}
                        {matches.length === 0 && <li className="p-1 text-xs text-tertiary">No message matches.</li>}
                        {matches.length > shown.length && (
                            <li>
                                <LemonButton
                                    size="xsmall"
                                    fullWidth
                                    center
                                    onClick={() => setShownCount(shownCount + OPTIONS_PAGE_SIZE)}
                                    data-attr="messaging-overview-message-filter-more"
                                >
                                    {`Show more (${matches.length - shown.length} left)`}
                                </LemonButton>
                            </li>
                        )}
                    </ul>
                </div>
            }
        >
            <LemonButton
                size="small"
                type="secondary"
                sideIcon={<IconChevronDown />}
                data-attr="messaging-overview-message-filter"
            >
                {`Messages: ${label}`}
            </LemonButton>
        </LemonDropdown>
    )
}
