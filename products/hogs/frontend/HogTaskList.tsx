import './hogWork.scss'

import { useValues } from 'kea'

import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@posthog/quill'

import type { HogTaskColumnEnumApi } from './generated/api.schemas'
import { HogFloat } from './HogFloat'
import { HogListSkeleton } from './HogListSkeleton'
import { hogLogic } from './hogLogic'
import { HogNotFound } from './HogNotFound'
import type { HogSectionProps } from './hogSections'
import { HogTaskDetail } from './HogTaskDetail'
import { HogTaskRow } from './HogTaskRow'
import { columns, visibleTask } from './hogWorkState'

const statusOrder: HogTaskColumnEnumApi[] = ['NeedsYou', 'InProgress', 'Todo', 'Done']

export function HogTaskList(props: HogSectionProps): JSX.Element {
    const { state, liveTasks } = useValues(hogLogic({ project: props.project, hog: props.hog }))
    if (!state) {
        return <HogListSkeleton label="Loading tasks" />
    }

    if (props.item) {
        const selected = state.tasks.find((task) => task.id === props.item)
        return selected ? (
            <HogTaskDetail key={selected.id} {...props} task={selected} />
        ) : (
            <HogNotFound
                title="Task not found"
                description="It may have been deleted, or the link is out of date."
                action="Back to tasks"
                onAction={() => props.onItem(null)}
            />
        )
    }

    const tasks = state.tasks.filter(visibleTask).sort((a, b) => b.updated_at.localeCompare(a.updated_at))
    if (!tasks.length) {
        return (
            <section className="HogsWorkZero">
                <HogFloat size={112} />
                <h3>No tasks yet</h3>
                <p>Tasks this Hog starts will appear here.</p>
            </section>
        )
    }

    return (
        <section className="space-y-2" aria-label="Tasks">
            {statusOrder.map((column) => {
                const rows = tasks.filter((task) => task.column === column)
                return rows.length > 0 ? (
                    <Collapsible key={column} variant="folder" defaultOpen>
                        <CollapsibleTrigger data-attr="hogs-task-status-toggle">
                            <span>{columns[column]}</span>
                            <span className="text-muted-foreground tabular-nums">{rows.length}</span>
                        </CollapsibleTrigger>
                        <CollapsibleContent className="ps-2">
                            <ul className="m-0 list-none p-0" role="list" aria-label={columns[column]}>
                                {rows.map((task) => (
                                    <li key={task.id}>
                                        <HogTaskRow hog={props.hog} task={task} working={liveTasks.has(task.id)} />
                                    </li>
                                ))}
                            </ul>
                        </CollapsibleContent>
                    </Collapsible>
                ) : null
            })}
        </section>
    )
}
