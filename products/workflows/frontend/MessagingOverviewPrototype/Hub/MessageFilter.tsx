// PROTOTYPE (throwaway): pick which messages and templates the whole page counts. Everything by default.
import { useState } from 'react'

import { IconChevronDown, IconSearch } from '@posthog/icons'
import { LemonButton, LemonCheckbox, LemonDropdown, LemonInput } from '@posthog/lemon-ui'

import { MESSAGES, Message } from '../prototypeData'
import { MessageBadges, TypeIcon } from '../shared/MessageBadges'
import { usePrototypeState } from '../shared/PrototypeState'

const PRESETS: { label: string; pick: (m: Message) => boolean }[] = [
    { label: 'All', pick: () => true },
    { label: 'None', pick: () => false },
    { label: 'Broadcasts', pick: (m) => m.source === 'broadcast' },
    { label: 'Workflows', pick: (m) => m.source === 'workflow' },
    { label: 'Transactional', pick: (m) => m.source === 'transactional' },
    { label: 'Email', pick: (m) => m.channel === 'email' },
    { label: 'Push', pick: (m) => m.channel === 'push' },
]

function FilterPanel(): JSX.Element {
    const { selectedIds, setSelectedIds } = usePrototypeState()
    const [search, setSearch] = useState('')
    const matches = MESSAGES.filter((m) =>
        `${m.name} ${m.sourceName}`.toLowerCase().includes(search.trim().toLowerCase())
    )
    const toggle = (id: string, on: boolean): void => {
        const next = new Set(selectedIds)
        on ? next.add(id) : next.delete(id)
        setSelectedIds(next)
    }
    return (
        <div className="flex w-[30rem] flex-col gap-2 p-2" data-attr="messaging-message-filter-panel">
            <LemonInput
                type="search"
                size="small"
                prefix={<IconSearch />}
                placeholder="Search messages and templates"
                value={search}
                onChange={setSearch}
                autoFocus
            />
            <div className="flex flex-wrap gap-1">
                {PRESETS.map((preset) => (
                    <LemonButton
                        key={preset.label}
                        size="xsmall"
                        type="secondary"
                        onClick={() => setSelectedIds(new Set(MESSAGES.filter(preset.pick).map((m) => m.id)))}
                    >
                        {preset.label}
                    </LemonButton>
                ))}
            </div>
            <ul className="m-0 flex max-h-[22rem] list-none flex-col overflow-y-auto p-0">
                {matches.map((m) => (
                    <li key={m.id}>
                        <label className="flex cursor-pointer items-center gap-2 rounded px-1.5 py-1.5 hover:bg-surface-secondary">
                            <LemonCheckbox checked={selectedIds.has(m.id)} onChange={(on) => toggle(m.id, on)} />
                            <TypeIcon message={m} />
                            <span className="min-w-0 flex-1">
                                <span className="block truncate text-sm font-medium">{m.name}</span>
                                <MessageBadges message={m} showAnomaly={false} />
                            </span>
                        </label>
                    </li>
                ))}
                {matches.length === 0 && <li className="p-2 text-xs text-tertiary">No message matches.</li>}
            </ul>
        </div>
    )
}

export function MessageFilter(): JSX.Element {
    const { selectedIds } = usePrototypeState()
    const count = selectedIds.size
    const label =
        count === MESSAGES.length ? `All (${MESSAGES.length})` : count === 0 ? 'None' : `${count} of ${MESSAGES.length}`
    return (
        <LemonDropdown overlay={<FilterPanel />} closeOnClickInside={false} placement="bottom-start">
            <LemonButton
                size="small"
                type="secondary"
                sideIcon={<IconChevronDown />}
                data-attr="messaging-message-filter"
            >
                Messages: {label}
            </LemonButton>
        </LemonDropdown>
    )
}
