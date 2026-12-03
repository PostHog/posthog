import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { IconPlus } from '@posthog/icons'
import { LemonButton, LemonTextArea } from '@posthog/lemon-ui'
import { Button, Text, Textarea } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { createPostHogWidgetNode } from 'scenes/notebooks/Nodes/NodeWrapper'
import { NotebookNodeProps, NotebookNodeType } from 'scenes/notebooks/types'

import { tasksLogic } from 'products/posthog_ai/frontend/logics/tasksLogic'
import type { tasksLogicType } from 'products/posthog_ai/frontend/logics/tasksLogic'
import { OriginProduct, TaskUpsertProps } from 'products/posthog_ai/frontend/types/taskTypes'

import { NotebookNodeBadge } from './components/NotebookNodeBadge'
import { notebookNodeLogic } from './notebookNodeLogic'

type NotebookNodeTaskCreateAttributes = {
    title: string
    description?: string
    severity?: string
}

function Component({ attributes }: NotebookNodeProps<NotebookNodeTaskCreateAttributes>): JSX.Element | null {
    const { createTask } = useActions<tasksLogicType>(tasksLogic)
    const { expanded } = useValues(notebookNodeLogic)
    const [title, setTitle] = useState<string>(attributes.title || '')
    const [description, setDescription] = useState<string>(attributes.description || '')
    const quillSurface = useQuillSurface()

    const onCreate = (): void => {
        const payload: TaskUpsertProps = {
            title: title,
            description: description,
            origin_product: OriginProduct.USER_CREATED,
        }
        createTask({ data: payload })
    }

    const parsedSeverity =
        attributes.severity ||
        attributes.description
            ?.split('\n')
            .map((l) => l.trim())
            .find((l) => l.toLowerCase().startsWith('severity:'))
            ?.split(':')[1]
            ?.trim() ||
        ''

    const severityBadge = parsedSeverity ? (
        <NotebookNodeBadge size="small" type={parsedSeverity.toLowerCase() === 'critical' ? 'danger' : 'warning'}>
            {parsedSeverity}
        </NotebookNodeBadge>
    ) : null

    if (quillSurface) {
        return expanded ? (
            <div data-quill className="p-2 flex flex-col gap-2">
                <Textarea
                    value={title}
                    onChange={(event) => setTitle(event.target.value)}
                    placeholder="Task title"
                    aria-label="Task title"
                    rows={1}
                />
                <Textarea
                    value={description}
                    onChange={(event) => setDescription(event.target.value)}
                    placeholder="Task description"
                    aria-label="Task description"
                    rows={3}
                    className="max-h-60"
                />
                <div className="flex justify-end">
                    <Button variant="primary" onClick={onCreate}>
                        <IconPlus />
                        Create as task
                    </Button>
                </div>
            </div>
        ) : (
            <div data-quill className="p-2 flex items-center gap-2">
                {severityBadge ?? (
                    <Text size="xs" variant="muted" render={<span />} className="truncate">
                        Click to open and review
                    </Text>
                )}
            </div>
        )
    }

    return expanded ? (
        <div className="p-2 flex flex-col gap-2">
            <LemonTextArea value={title} onChange={setTitle} placeholder="Task title" minRows={1} maxRows={3} />
            <LemonTextArea
                value={description}
                onChange={setDescription}
                placeholder="Task description"
                minRows={3}
                maxRows={10}
            />
            <div className="flex justify-end">
                <LemonButton icon={<IconPlus />} size="small" onClick={onCreate} type="primary">
                    Create as task
                </LemonButton>
            </div>
        </div>
    ) : (
        <div className="p-2 flex items-center gap-2 text-muted">
            {severityBadge}
            {!parsedSeverity ? <span className="truncate">Click to open and review</span> : null}
        </div>
    )
}

export const NotebookNodeTaskCreate = createPostHogWidgetNode<NotebookNodeTaskCreateAttributes>({
    nodeType: NotebookNodeType.TaskCreate,
    titlePlaceholder: 'Suggested task',
    startExpanded: false,
    Component,
    resizeable: false,
    heightEstimate: '10rem',
    minHeight: '8rem',
    attributes: {
        title: { default: '' },
        description: { default: '' },
        severity: { default: '' },
    },
})
