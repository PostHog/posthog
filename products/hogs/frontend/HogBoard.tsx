import './hogsWorkspace.scss'
import './hogWork.scss'

import { useAsyncActions, useValues } from 'kea'
import { createPortal } from 'react-dom'

import { IconChevronDown, IconChevronRight, IconColumns, IconFilter, IconList, IconPlus } from '@posthog/icons'
import {
    Button,
    Checkbox,
    Popover,
    PopoverContent,
    PopoverTrigger,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    ToggleGroup,
    ToggleGroupItem,
} from '@posthog/quill'

import { useLocalStorage } from 'lib/hooks/useLocalStorage'
import { userLogic } from 'scenes/userLogic'

import type { HogTaskApi, HogTaskColumnEnumApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'
import { HogFloat } from './HogFloat'
import { HogListSkeleton } from './HogListSkeleton'
import { hogLogic } from './hogLogic'
import { HogNotFound } from './HogNotFound'
import type { HogSectionProps } from './hogSections'
import { HogTaskDetail } from './HogTaskDetail'
import { HogTaskMark } from './HogTaskMark'
import { HogTaskRow } from './HogTaskRow'
import { columns, variantName, visibleTask } from './hogWorkState'
import { NewHogTask } from './NewHogTask'
import { useHogHeaderActions } from './useHogHeaderActions'

const groupOrder: HogTaskColumnEnumApi[] = ['NeedsYou', 'InProgress', 'Todo', 'Done']

export function HogBoard(props: HogSectionProps): JSX.Element {
    const { state, liveTasks } = useValues(hogLogic({ project: props.project, hog: props.hog }))
    const commandLogic = hogCommandLogic({ project: props.project, hog: props.hog, intent: 'board' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const toolbar = useHogHeaderActions()
    const { user } = useValues(userLogic)
    const [board, setBoard] = useLocalStorage<boolean>(`hogs.tasks.board.${user?.uuid ?? 'anonymous'}`, false)
    const viewer = user?.uuid ?? 'anonymous'
    const [source, setSource] = useLocalStorage<boolean>(`hogs.tasks.group.${viewer}`, false)
    const [order, setOrder] = useLocalStorage<string>(`hogs.tasks.order.${viewer}`, 'Updated')
    const [properties, setProperties] = useLocalStorage<string[]>(`hogs.tasks.properties.${viewer}`, [
        'Source',
        'Model',
        'Date',
    ])
    if (!state) {
        return <HogListSkeleton label="Loading tasks" />
    }
    if (props.item === 'new' || props.item === 'new-running') {
        return <NewHogTask {...props} />
    }
    const unknownItem = !!props.item && !state.tasks.some((t) => t.id === props.item)
    if (unknownItem) {
        return (
            <HogNotFound
                title="Task not found"
                description="It may have been deleted, or the link is out of date."
                action="Back to tasks"
                onAction={() => props.onItem(null)}
            />
        )
    }
    const tasks = state.tasks
        .filter(visibleTask)
        .sort((a, b) =>
            order === 'Title'
                ? a.title.localeCompare(b.title)
                : order === 'Created'
                  ? b.created_at.localeCompare(a.created_at)
                  : b.updated_at.localeCompare(a.updated_at)
        )
    if (!tasks.length) {
        return (
            <section className="HogsWorkZero">
                <HogFloat size={112} />
                <h3>No tasks yet</h3>
                <p>Give the agent something to work on, or queue it for later.</p>
                <Button variant="outline" onClick={() => props.onItem('new')}>
                    <IconPlus />
                    New task
                </Button>
            </section>
        )
    }
    const allDone = tasks.every((t) => t.column === 'Done')
    const childCounts = new Map<string, number>()
    for (const t of tasks) {
        if (t.parent) {
            childCounts.set(t.parent, (childCounts.get(t.parent) ?? 0) + 1)
        }
    }
    const selected = tasks.find((t) => t.id === props.item)
    if (selected) {
        return <HogTaskDetail key={selected.id} {...props} task={selected} />
    }
    const group = (t: HogTaskApi): string => (source && !board ? variantName(t.added_by) : columns[t.column])
    const groups = board
        ? Object.values(columns)
        : source
          ? [...new Set(tasks.map(group))]
          : groupOrder.filter((c) => c === 'Todo' || tasks.some((task) => task.column === c)).map((c) => columns[c])
    const actions = (
        <div className="HogsTaskTools">
            <ToggleGroup
                variant="outline"
                aria-label="Task view"
                value={[board ? 'board' : 'list']}
                onValueChange={(next: string[]) => {
                    if (next[0]) {
                        setBoard(next[0] === 'board')
                    }
                }}
            >
                <ToggleGroupItem value="list" aria-label="List view">
                    <IconList />
                </ToggleGroupItem>
                <ToggleGroupItem value="board" aria-label="Board view">
                    <IconColumns />
                </ToggleGroupItem>
            </ToggleGroup>
            <Popover>
                <PopoverTrigger render={<Button aria-label="Display" tooltip="Display" />}>
                    <IconFilter />
                    <IconChevronDown />
                </PopoverTrigger>
                <PopoverContent align="end" className="HogsTaskDisplay">
                    <div className="HogsTaskDisplay__row">
                        <span>Group by</span>
                        <Select
                            value={source && !board ? 'Source' : 'Status'}
                            onValueChange={(next) => setSource(next === 'Source')}
                        >
                            <SelectTrigger
                                size="sm"
                                aria-label="Group by"
                                disabledReason={board ? 'The board always groups by status' : undefined}
                            >
                                <SelectValue />
                            </SelectTrigger>
                            <SelectContent>
                                {['Status', 'Source'].map((value) => (
                                    <SelectItem key={value} value={value}>
                                        {value}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                    </div>
                    <div className="HogsTaskDisplay__row">
                        <span>Order by</span>
                        <Select value={order} onValueChange={(next) => setOrder(String(next))}>
                            <SelectTrigger size="sm" aria-label="Order by">
                                <SelectValue />
                            </SelectTrigger>
                            <SelectContent>
                                {['Updated', 'Created', 'Title'].map((value) => (
                                    <SelectItem key={value} value={value}>
                                        {value}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                    </div>
                    <div className="HogsTaskDisplay__properties" role="group" aria-label="Shown on each task">
                        {['Source', 'Model', 'Date'].map((p) => (
                            <Checkbox
                                key={p}
                                size="sm"
                                checked={properties.includes(p)}
                                onCheckedChange={() =>
                                    setProperties((prev) =>
                                        prev.includes(p) ? prev.filter((x) => x !== p) : [...prev, p]
                                    )
                                }
                            >
                                {p}
                            </Checkbox>
                        ))}
                    </div>
                </PopoverContent>
            </Popover>
        </div>
    )
    return (
        <section>
            {toolbar ? createPortal(actions, toolbar) : actions}
            {error && <p role="alert">{error}</p>}
            <div className={board ? 'HogsWorkBoard' : 'space-y-3'}>
                {groups.map((title) => {
                    const rows = tasks.filter((t) => group(t) === title)
                    const column = groupOrder.find((c) => columns[c] === title)
                    return (
                        <details
                            key={title}
                            open={board || source || title !== columns.Done || allDone}
                            className="HogsWorkGroup"
                            data-empty={rows.length === 0 || undefined}
                            onDragOver={(e) => {
                                if (!source || board) {
                                    e.preventDefault()
                                }
                            }}
                            onDrop={(e) => {
                                e.preventDefault()
                                const task = tasks.find(
                                    (t) => t.id === e.dataTransfer.getData('application/x-hogs-task')
                                )
                                if (!busy && task && column && task.column !== column) {
                                    void run({ kind: 'MoveTask', task: task.id, column })
                                }
                            }}
                        >
                            <summary
                                className="HogsWorkGroup__heading"
                                onClick={board ? (event) => event.preventDefault() : undefined}
                            >
                                <IconChevronRight className="HogsGroupChevron" />
                                {column && <HogTaskMark state={column} />}
                                {title} <small>{rows.length}</small>
                                {(column === 'InProgress' || column === 'Todo') && (
                                    <Button
                                        size="icon-xs"
                                        variant="default"
                                        aria-label={`New task in ${title}`}
                                        onClick={(event) => {
                                            event.preventDefault()
                                            props.onItem(column === 'InProgress' ? 'new-running' : 'new')
                                        }}
                                    >
                                        <IconPlus />
                                    </Button>
                                )}
                            </summary>
                            {rows.length ? (
                                rows.map((t) => (
                                    <HogTaskRow
                                        key={t.id}
                                        task={t}
                                        subtasks={childCounts.get(t.id)}
                                        properties={properties}
                                        working={liveTasks.has(t.id)}
                                        onOpen={() => props.onItem(t.id)}
                                    />
                                ))
                            ) : (
                                <p className="HogsWorkEmpty">No tasks</p>
                            )}
                        </details>
                    )
                })}
            </div>
        </section>
    )
}
