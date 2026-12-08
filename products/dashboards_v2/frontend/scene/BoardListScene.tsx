import { useActions, useValues } from 'kea'

import { IconPlusSmall, IconTrash } from '@posthog/icons'
import {
    Button,
    Card,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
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
import { AnalyticsOwner } from 'scenes/analytics/AnalyticsOwner'
import { sceneConfigurations } from 'scenes/scenes'
import { Scene, SceneExport } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneMenuBar, SceneMenuBarItem, SceneMenuBarMenu } from '~/layout/scenes/components/SceneMenuBar'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { AccessControlLevel, AccessControlResourceType } from '~/types'

import type { BoardListItemApi } from 'products/dashboards/frontend/generated/api.schemas'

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
    const { deleteBoard, createBoard, loadBoards } = useActions(boardListSceneLogic)
    const { creatingBoard, boardsLoadFailed } = useValues(boardListSceneLogic)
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
            {boardsLoadFailed ? (
                <Empty>
                    <EmptyHeader>
                        <EmptyTitle>Could not load dashboards</EmptyTitle>
                        <EmptyDescription>Something went wrong fetching your dashboards.</EmptyDescription>
                    </EmptyHeader>
                    <EmptyContent>
                        <Button size="sm" variant="outline" onClick={loadBoards}>
                            Try again
                        </Button>
                    </EmptyContent>
                </Empty>
            ) : (
                <Card size="sm" flush className="pt-0">
                    <Table fullWidth size="sm" className="[--quill-table-sticky-bg:var(--card)]">
                        <TableHeader>
                            <TableRow>
                                <TableHead expand>Name</TableHead>
                                <TableHead>Folder</TableHead>
                                <TableHead>Owner</TableHead>
                                <TableHead>Last saved</TableHead>
                                <TableHead>Last viewed by me</TableHead>
                                <TableHead />
                            </TableRow>
                        </TableHeader>
                        <BoardRows onDelete={deleteBoard} editDisabledReason={editDisabledReason} />
                    </Table>
                </Card>
            )}
        </SceneContent>
    )
}

function BoardRows({
    onDelete,
    editDisabledReason,
}: {
    onDelete: (board: BoardListItemApi) => void
    editDisabledReason: string | null
}): JSX.Element {
    const { boards, boardsLoading } = useValues(boardListSceneLogic)

    if (boardsLoading && boards.length === 0) {
        return (
            <TableBody>
                <TableRow>
                    <TableCell colSpan={6}>
                        <Skeleton className="h-4 w-full" />
                    </TableCell>
                </TableRow>
            </TableBody>
        )
    }
    if (boards.length === 0) {
        return (
            <TableEmpty colSpan={6}>
                <Empty>
                    <EmptyHeader>
                        <EmptyTitle>No dashboards yet</EmptyTitle>
                        <EmptyDescription>Create a dashboard to see it here.</EmptyDescription>
                    </EmptyHeader>
                </Empty>
            </TableEmpty>
        )
    }
    return (
        <TableBody>
            {boards.map((board) => (
                <TableRow key={board.uid}>
                    <TableCell expand>
                        <Button
                            variant="link-foreground"
                            size="sm"
                            nativeButton={false}
                            left
                            render={<LinkPrimitive to={urls.dashboardV2(board.uid)} />}
                            className="min-w-0 shrink"
                        >
                            <span className="truncate">{board.title}</span>
                        </Button>
                    </TableCell>
                    <TableCell>{board.folder || '-'}</TableCell>
                    <TableCell>
                        <AnalyticsOwner owner={board.created_by} />
                    </TableCell>
                    <TableCell>
                        <TZLabel time={board.last_modified_at} />
                    </TableCell>
                    <TableCell>{board.last_viewed_at ? <TZLabel time={board.last_viewed_at} /> : '-'}</TableCell>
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
        </TableBody>
    )
}

function deleteDisabledReason(board: BoardListItemApi, editDisabledReason: string | null): string | undefined {
    if (board.managed_by !== 'native') {
        return 'This dashboard is read-only'
    }
    return editDisabledReason ?? undefined
}
