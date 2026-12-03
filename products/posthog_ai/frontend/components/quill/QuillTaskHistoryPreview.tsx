import { useActions, useValues } from 'kea'

import { Button, ButtonGroup, Skeleton, Spinner, Text } from '@posthog/quill-primitives'

import { urls } from 'scenes/urls'

import { taskHistoryLogic } from '../../logics/taskHistoryLogic'
import { compactTimeAgo, isTaskInProgress } from '../../scenes/TaskTracker/components/taskHistoryUtils'
import { taskTrackerSceneLogic } from '../../scenes/TaskTracker/taskTrackerSceneLogic'

export function QuillTaskHistoryPreview(): JSX.Element | null {
    const { previewTasks, previewRowCount } = useValues(taskHistoryLogic)
    const { toggleHistory, openExistingTask } = useActions(taskTrackerSceneLogic)

    if (previewRowCount === 0) {
        return null
    }

    return (
        <div className="flex w-full max-w-120 flex-col gap-1 self-center px-3">
            <div className="flex items-center justify-between gap-2">
                <Text size="xs" weight="medium" variant="muted" render={<h3 className="m-0" />}>
                    Recent tasks
                </Text>
                <Button onClick={() => toggleHistory()} data-attr="task-view-all-history">
                    View all
                </Button>
            </div>
            {previewTasks === null ? (
                // The same rows as the loaded list, so nothing moves when the tasks arrive.
                <ButtonGroup orientation="vertical" className="w-full" aria-hidden>
                    {Array.from({ length: previewRowCount }, (_, index) => (
                        <Button
                            key={index}
                            variant="outline"
                            nativeButton={false}
                            className="pointer-events-none w-full justify-between gap-2"
                            render={<div />}
                        >
                            <Skeleton className="h-3.5 w-2/3 rounded-sm" />
                            <Skeleton className="h-3 w-6 rounded-sm" />
                        </Button>
                    ))}
                </ButtonGroup>
            ) : (
                <ButtonGroup orientation="vertical" className="w-full">
                    {previewTasks.map((task) => (
                        <Button
                            key={task.id}
                            variant="outline"
                            nativeButton={false}
                            // The app's global link color would tint the row, so it keeps the button's text color.
                            className="w-full justify-between gap-2 text-foreground hover:text-foreground"
                            render={
                                // eslint-disable-next-line react/forbid-elements
                                <a
                                    href={urls.taskDetail(task.id)}
                                    onClick={(event) => {
                                        event.preventDefault()
                                        openExistingTask(task)
                                    }}
                                    data-attr="task-open-history-preview"
                                />
                            }
                        >
                            <span className="min-w-0 truncate">{task.title || task.slug}</span>
                            {isTaskInProgress(task) ? (
                                <Spinner aria-label="Working" />
                            ) : (
                                <Text size="xs" variant="muted" render={<span translate="no" />}>
                                    {compactTimeAgo(task.updated_at)}
                                </Text>
                            )}
                        </Button>
                    ))}
                </ButtonGroup>
            )}
        </div>
    )
}
