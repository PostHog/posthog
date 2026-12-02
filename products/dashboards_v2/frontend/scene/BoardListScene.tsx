import { useActions, useValues } from 'kea'

import { IconPlusSmall, IconTrash } from '@posthog/icons'
import {
    Button,
    Skeleton,
    Table,
    TableBody,
    TableCell,
    TableEmpty,
    TableHead,
    TableHeader,
    TableRow,
} from '@posthog/quill'

import { FlaggedFeature } from 'lib/components/FlaggedFeature'
import { NotFound } from 'lib/components/NotFound'
import { TZLabel } from 'lib/components/TZLabel'
import { FEATURE_FLAGS } from 'lib/constants'
// oxlint-disable-next-line no-restricted-imports
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { sceneConfigurations } from 'scenes/scenes'
import { Scene, SceneExport } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneMenuBar, SceneMenuBarItem, SceneMenuBarMenu } from '~/layout/scenes/components/SceneMenuBar'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { AccessControlLevel, AccessControlResourceType } from '~/types'

import type { BoardSummaryApi } from 'products/dashboards/frontend/generated/api.schemas'

import { boardListSceneLogic } from './boardListSceneLogic'

export const scene: SceneExport = {
    component: BoardListScene,
    logic: boardListSceneLogic,
}

export function BoardListScene(): JSX.Element {
    return (
        <FlaggedFeature flag={FEATURE_FLAGS.DASHBOARD_V2} fallback={<NotFound object="page" />}>
            <FlaggedFeature flag={FEATURE_FLAGS.DASHBOARD_V2_USERS} fallback={<NotFound object="page" />}>
                <BoardList />
            </FlaggedFeature>
        </FlaggedFeature>
    )
}

function BoardList(): JSX.Element {
    const { deleteBoard, createBoard } = useActions(boardListSceneLogic)
    const { creatingBoard } = useValues(boardListSceneLogic)
    const editDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.Dashboard,
        AccessControlLevel.Editor
    )

    return (
        <SceneContent>
            <SceneMenuBar>
                <SceneMenuBarMenu label="File" dataAttr="dashboards-v2-menubar-file">
                    <SceneMenuBarItem
                        data-attr="dashboards-v2-menubar-new-dashboard"
                        disabledReason={editDisabledReason ?? (creatingBoard ? 'Creating a dashboard…' : undefined)}
                        onClick={createBoard}
                    >
                        <IconPlusSmall />
                        New dashboard
                    </SceneMenuBarItem>
                </SceneMenuBarMenu>
            </SceneMenuBar>
            <SceneTitleSection
                name="Dashboards v2"
                resourceType={{ type: sceneConfigurations[Scene.Dashboards].iconType || 'default_icon_type' }}
                actions={
                    <div className="flex items-center gap-2">
                        <Button
                            variant="outline"
                            data-attr="dashboards-v2-demo"
                            render={<LinkPrimitive to={urls.dashboardV2()} />}
                        >
                            Demo dashboard
                        </Button>
                        <Button
                            variant="primary"
                            data-attr="dashboards-v2-new-dashboard"
                            loading={creatingBoard}
                            disabledReason={editDisabledReason ?? undefined}
                            onClick={createBoard}
                        >
                            New dashboard
                        </Button>
                    </div>
                }
            />
            <Table fullWidth>
                <TableHeader>
                    <TableRow>
                        <TableHead>Name</TableHead>
                        <TableHead>Folder</TableHead>
                        <TableHead>Last saved</TableHead>
                        <TableHead />
                    </TableRow>
                </TableHeader>
                <TableBody>
                    <BoardRows onDelete={deleteBoard} editDisabledReason={editDisabledReason} />
                </TableBody>
            </Table>
        </SceneContent>
    )
}

function BoardRows({
    onDelete,
    editDisabledReason,
}: {
    onDelete: (board: BoardSummaryApi) => void
    editDisabledReason: string | null
}): JSX.Element {
    const { boards, boardsLoading, boardsLoadFailed } = useValues(boardListSceneLogic)
    const { loadBoards } = useActions(boardListSceneLogic)

    if (boardsLoading && boards.length === 0) {
        return (
            <TableRow>
                <TableCell colSpan={4}>
                    <Skeleton className="h-4 w-full" />
                </TableCell>
            </TableRow>
        )
    }
    if (boardsLoadFailed) {
        return (
            <TableRow>
                <TableEmpty colSpan={4}>
                    <div className="flex flex-col items-center gap-2">
                        Could not load dashboards
                        <Button size="sm" variant="outline" onClick={loadBoards}>
                            Try again
                        </Button>
                    </div>
                </TableEmpty>
            </TableRow>
        )
    }
    if (boards.length === 0) {
        return (
            <TableRow>
                <TableEmpty colSpan={4}>No dashboards yet</TableEmpty>
            </TableRow>
        )
    }
    return (
        <>
            {boards.map((board) => (
                <TableRow key={board.uid}>
                    <TableCell>
                        <LinkPrimitive to={urls.dashboardV2(board.uid)}>{board.title}</LinkPrimitive>
                    </TableCell>
                    <TableCell>{board.folder || '-'}</TableCell>
                    <TableCell>
                        <TZLabel time={board.last_modified_at} />
                    </TableCell>
                    <TableCell className="text-right">
                        <Button
                            size="sm"
                            variant="destructive-outline"
                            aria-label="Delete"
                            tooltip="Delete"
                            disabledReason={deleteDisabledReason(board, editDisabledReason)}
                            onClick={() => onDelete(board)}
                        >
                            <IconTrash />
                        </Button>
                    </TableCell>
                </TableRow>
            ))}
        </>
    )
}

function deleteDisabledReason(board: BoardSummaryApi, editDisabledReason: string | null): string | undefined {
    if (board.managed_by !== 'native') {
        return 'This dashboard is read-only'
    }
    return editDisabledReason ?? undefined
}
