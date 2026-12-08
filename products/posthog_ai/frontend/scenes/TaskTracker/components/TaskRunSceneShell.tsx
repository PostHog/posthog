import { useActions, useValues } from 'kea'
import { type ReactNode, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconArchive, IconChevronLeft } from '@posthog/icons'
import { LemonDivider } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill-primitives'

import { dayjs } from 'lib/dayjs'
import { ButtonPrimitive } from 'lib/ui/Button/ButtonPrimitives'
import { cn } from 'lib/utils/css-classes'
import { urls } from 'scenes/urls'

import { QuillSceneName } from '~/layout/scenes/components/QuillSceneName'
import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneHeader } from '~/layout/scenes/components/sceneHeader/SceneHeader'
import { SceneHeaderTrail } from '~/layout/scenes/components/sceneHeader/SceneHeaderTrail'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import {
    ScenePanel,
    ScenePanelActionsSection,
    ScenePanelDivider,
    ScenePanelInfoSection,
} from '~/layout/scenes/SceneLayout'
import { TodaySessionIcon } from '~/layout/today/TodaySessionIcon'
import { TodaySessionPinButton } from '~/layout/today/TodaySessionPinButton'
import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { TodaySidebarBreadcrumb } from '~/layout/today/TodaySidebarBreadcrumb'
import { sessionIconFields } from '~/layout/today/todayWorkItems'

import type { TaskRunDetailDTOApi } from 'products/tasks/frontend/generated/api.schemas'

import { TaskSourceIcon } from '../../../components/TaskSourceIcon'
import { useThreadSkin } from '../../../hooks/useThreadSkin'
import type { Task } from '../../../types/taskTypes'
import { QuillTaskMenu } from './QuillTaskMenu'
import { TaskDebugLogsPanelToggle } from './TaskDebugLogsPanelToggle'
import { TaskPanelSkeleton, TaskRunMetadataSkeleton } from './taskDetailSkeletons'
import { TaskErrorBanner } from './TaskErrorBanner'
import { TaskRunMetadata } from './TaskRunMetadata'

export interface TaskRunSceneShellProps {
    /** The loaded task, or `null` while loading (or during an optimistic create, before it exists). */
    task: Task | null
    /** The run whose metadata heads the thread, or `null` while loading. */
    selectedRun: TaskRunDetailDTOApi | null
    /** Drives the title/panel/metadata skeletons — the single unified loading affordance for the header. */
    isHeaderLoading?: boolean
    /** Title-bar action buttons (or their skeleton). Supplied by the caller so the shell stays presentational. */
    titleActions?: JSX.Element
    /** Omitting this leaves the title read-only, which is what the create thread needs: it renders this shell before the task exists. */
    onRename?: (title: string) => void
    onArchive: () => void
    taskError: string | null
    onRetry: () => void
    isMobile: boolean
    /** Off when a tab bar sits right under the header and draws its own rule. */
    headerDivider?: boolean
    /** The run-log slot (the streamed thread). */
    children: ReactNode
}

/**
 * The task-run scene chrome — scene panel, title header, run metadata, divider — around a run-log slot.
 * Purely presentational: both the detail page (wired from `taskDetailSceneLogic`) and the optimistic
 * create thread render it, so the thread keeps the same layout across the `/tasks/new → /tasks/:id` handoff.
 */
export function TaskRunSceneShell({
    task,
    selectedRun,
    isHeaderLoading = false,
    titleActions,
    onRename,
    onArchive,
    taskError,
    onRetry,
    isMobile,
    headerDivider = true,
    children,
}: TaskRunSceneShellProps): JSX.Element {
    const skin = useThreadSkin()
    const { todayRailEnabled, phoneLayout, phoneHeaderHidden, sidebarBreadcrumbShown } = useValues(todayShellLogic)
    const { goBackOnPhone } = useActions(todayShellLogic)
    const todayPhone = todayRailEnabled && phoneLayout
    const [menuSlot, setMenuSlot] = useState<HTMLDivElement | null>(null)
    return (
        <SceneContent className="h-full min-h-0 gap-y-0">
            {/* The quill skin moves the panel's facts and actions into the title's overflow menu (QuillTaskMenu). */}
            {skin === 'lemon' && (
                <ScenePanel>
                    {isHeaderLoading ? (
                        <TaskPanelSkeleton />
                    ) : task ? (
                        <>
                            <ScenePanelInfoSection>
                                <div className="flex flex-col gap-3">
                                    <div>
                                        <div className="text-xs text-muted mb-1">Task ID</div>
                                        <div className="font-mono text-sm">{task.slug}</div>
                                    </div>
                                    <div>
                                        <div className="text-xs text-muted mb-1">Repository</div>
                                        <div className="text-sm">{task.repository}</div>
                                    </div>
                                    <div>
                                        <div className="text-xs text-muted mb-1">Created by</div>
                                        <div className="text-sm">
                                            {task.created_by?.first_name || task.created_by?.email || 'Unknown'}
                                        </div>
                                    </div>
                                    <div>
                                        <div className="text-xs text-muted mb-1">Created</div>
                                        <div className="text-sm">
                                            {dayjs(task.created_at).format('MMM D, YYYY HH:mm')}
                                        </div>
                                    </div>
                                </div>
                            </ScenePanelInfoSection>

                            <ScenePanelDivider />

                            <TaskDebugLogsPanelToggle />

                            <ScenePanelActionsSection>
                                <ButtonPrimitive menuItem variant="danger" onClick={onArchive}>
                                    <IconArchive />
                                    Archive task
                                </ButtonPrimitive>
                            </ScenePanelActionsSection>
                        </>
                    ) : null}
                </ScenePanel>
            )}

            {taskError && !task ? (
                <TaskErrorBanner
                    title="We couldn't load this task."
                    message={taskError}
                    onRetry={onRetry}
                    dataAttr="task-load-error"
                    className="max-w-200"
                />
            ) : (
                <>
                    {taskError && (
                        <TaskErrorBanner
                            title="We couldn't load this task."
                            message={taskError}
                            onRetry={onRetry}
                            dataAttr="task-load-error"
                            className="max-w-200"
                        />
                    )}

                    {skin === 'quill' ? (
                        <>
                            <SceneHeader
                                className={cn(taskError && 'mt-4')}
                                trail={
                                    <SceneHeaderTrail
                                        lead={
                                            sidebarBreadcrumbShown ? (
                                                <TodaySidebarBreadcrumb />
                                            ) : phoneHeaderHidden ? (
                                                <Button
                                                    variant="default"
                                                    size="icon-lg"
                                                    className="-ms-2"
                                                    aria-label="Back"
                                                    onClick={goBackOnPhone}
                                                    data-attr="today-phone-back"
                                                >
                                                    <IconChevronLeft />
                                                </Button>
                                            ) : undefined
                                        }
                                        parent={
                                            isMobile && !todayPhone
                                                ? { name: 'PostHog AI', path: urls.ai() }
                                                : undefined
                                        }
                                        icon={<TodaySessionIcon item={sessionIconFields(task?.latest_run)} />}
                                        iconLeadsName
                                    />
                                }
                                name={
                                    <QuillSceneName
                                        name={task?.title || 'Task'}
                                        isLoading={isHeaderLoading}
                                        onChange={onRename}
                                        canEdit={!!onRename}
                                        // One write when the field is left, rather than one per keystroke.
                                        saveOnBlur
                                        renameDebounceMs={0}
                                        editDataAttr="task-rename"
                                        suffix={
                                            todayRailEnabled &&
                                            task && (
                                                <TodaySessionPinButton
                                                    sessionId={task.id}
                                                    name={task.title || 'Task'}
                                                />
                                            )
                                        }
                                    />
                                }
                                menuSlotRef={setMenuSlot}
                                // One element, so a scene narrower than 576px keeps all of it. The block hides every
                                // action but the last there, and the task menu does not hold these actions.
                                actions={titleActions}
                            />
                            {task &&
                                menuSlot &&
                                createPortal(
                                    <QuillTaskMenu task={task} selectedRun={selectedRun} onArchive={onArchive} />,
                                    menuSlot
                                )}
                        </>
                    ) : (
                        <header className={cn('flex flex-col gap-y-2 px-4 pt-2', taskError && 'mt-4')}>
                            <SceneTitleSection
                                className="-mt-2"
                                name={task?.title || 'Task'}
                                description={null}
                                resourceType={{
                                    type: 'task',
                                    forceIcon: (
                                        <TaskSourceIcon
                                            originProduct={task?.origin_product}
                                            environment={task?.latest_run?.environment}
                                        />
                                    ),
                                }}
                                isLoading={isHeaderLoading}
                                canEdit={!!onRename}
                                onNameChange={onRename}
                                // One write when the field is left, rather than one per keystroke.
                                saveOnBlur
                                renameDebounceMs={0}
                                forceBackTo={
                                    isMobile
                                        ? {
                                              key: 'posthog-ai',
                                              name: 'PostHog AI',
                                              path: urls.ai(),
                                          }
                                        : undefined
                                }
                                actions={titleActions}
                            />

                            {isHeaderLoading ? (
                                <TaskRunMetadataSkeleton />
                            ) : (
                                selectedRun && <TaskRunMetadata selectedRun={selectedRun} />
                            )}

                            {headerDivider && <LemonDivider className="hidden lg:block mb-0 mt-2" />}
                        </header>
                    )}

                    {children}
                </>
            )}
        </SceneContent>
    )
}
