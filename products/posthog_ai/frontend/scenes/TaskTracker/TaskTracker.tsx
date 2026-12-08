import { useValues } from 'kea'

import { AllowTrainingCallout } from 'lib/components/AllowTrainingCallout/AllowTrainingCallout'
import { useWindowSize } from 'lib/hooks/useWindowSize'
import { cn } from 'lib/utils/css-classes'
import { SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { sceneLayoutLogic } from '~/layout/scenes/sceneLayoutLogic'
import { ProductKey } from '~/queries/schema/schema-general'

import { useThreadSkin } from '../../hooks/useThreadSkin'
import { TaskComposer } from './components/TaskComposer'
import { TaskCreateThread } from './components/TaskCreateThread'
import { TaskDetailPage } from './components/TaskDetailPage'
import { taskTrackerSceneLogic } from './taskTrackerSceneLogic'

export interface TaskTrackerProps {
    /** From the `/tasks/:taskId` route. A UUID selects a task; `new` or absent shows the composer. */
    taskId?: string
    titleActions?: JSX.Element
}

export const scene: SceneExport<TaskTrackerProps> = {
    component: TaskTracker,
    logic: taskTrackerSceneLogic,
    productKey: ProductKey.TASKS,
    paramsToProps: ({ params: { taskId } }) => ({ taskId }),
}

export function TaskTracker({ taskId, titleActions }: TaskTrackerProps): JSX.Element {
    const { isWindowLessThan } = useWindowSize()
    const isMobile = isWindowLessThan('lg')
    const { activeCreation } = useValues(taskTrackerSceneLogic)
    const { sceneLayoutConfig } = useValues(sceneLayoutLogic)
    const skin = useThreadSkin()
    // This scene pads its content and the AI page that embeds the run does not. The quill header must span the scene and
    // the run clips its overflow, so the run cancels the padding here and grows by the 16px it moves up.
    const cancelScenePadding = skin === 'quill' && sceneLayoutConfig?.layout === 'app-full-scene-height'

    const selectedTaskId = taskId && taskId !== 'new' ? taskId : null

    if (selectedTaskId || activeCreation) {
        return (
            <div
                className={cn(
                    'flex flex-col h-full min-h-0',
                    cancelScenePadding && '-mx-4 -mt-4 h-[calc(100%+var(--spacing)*4)]'
                )}
            >
                <AllowTrainingCallout featureName={selectedTaskId ? 'PostHog Desktop' : 'Tasks'} />
                <div className="flex flex-1 min-h-0 flex-col overflow-hidden">
                    {selectedTaskId ? (
                        <TaskDetailPage taskId={selectedTaskId} isMobile={isMobile} titleActions={titleActions} />
                    ) : (
                        <TaskCreateThread streamKey={activeCreation!.streamKey} isMobile={isMobile} />
                    )}
                </div>
            </div>
        )
    }

    return (
        <SceneContent className="h-full">
            <AllowTrainingCallout featureName="Tasks" />
            <div className="flex flex-1 min-h-0 flex-col overflow-hidden">
                <TaskComposer />
            </div>
        </SceneContent>
    )
}
