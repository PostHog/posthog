import { useActions, useValues } from 'kea'
import { useEffect, useRef } from 'react'

import { IconGlobe } from '@posthog/icons'
import { Badge, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { QuillSceneName } from '~/layout/scenes/components/QuillSceneName'

import { accountDashboardLogic } from './accountDashboardLogic'
import { accountDashboardViewLogic } from './accountDashboardViewLogic'

interface AccountViewNameProps {
    projectId: number
    viewId: string
}

export function AccountViewName({ projectId, viewId }: AccountViewNameProps): JSX.Element {
    const logic = accountDashboardViewLogic({ projectId, viewId })
    const { name, canEdit, visibility, syncedWithTemplate, sourceTemplate } = useValues(logic)
    const { renameView } = useActions(logic)
    const { namingViewId } = useValues(accountDashboardLogic)
    const { setNamingViewId } = useActions(accountDashboardLogic)
    const naming = namingViewId === viewId
    const containerRef = useRef<HTMLDivElement>(null)

    // QuillSceneName only focuses a field the person opened, so a view that opens ready for its name focuses it here.
    useEffect(() => {
        if (naming) {
            containerRef.current?.querySelector('input')?.select()
        }
    }, [naming])

    return (
        // The /dashboard-v2 title size, inside the scene name's fixed 28px box so the row keeps its height.
        <div
            ref={containerRef}
            className="contents [&_h1]:text-lg [&_[data-attr=account-view-name-edit]]:text-lg [&_[data-attr=scene-title-textarea]]:text-lg"
        >
            <QuillSceneName
                name={name}
                canEdit={canEdit}
                forceEdit={naming}
                saveOnBlur
                onChange={(next) => {
                    renameView(next)
                    setNamingViewId(null)
                }}
                editDataAttr="account-view-name-edit"
                suffix={
                    visibility === 'team' || (syncedWithTemplate && sourceTemplate) ? (
                        <span className="flex min-w-0 items-center gap-1">
                            {visibility === 'team' ? (
                                <Tooltip>
                                    <TooltipTrigger
                                        render={
                                            <span
                                                className="flex text-muted-foreground"
                                                aria-label="Shared with your team"
                                            />
                                        }
                                    >
                                        <IconGlobe />
                                    </TooltipTrigger>
                                    <TooltipContent>Shared with your team</TooltipContent>
                                </Tooltip>
                            ) : null}
                            {syncedWithTemplate && sourceTemplate ? (
                                <Tooltip>
                                    <TooltipTrigger
                                        render={
                                            <Badge
                                                className="max-w-48 truncate"
                                                data-attr="account-view-template-sync-badge"
                                            />
                                        }
                                    >
                                        {sourceTemplate.name}
                                    </TooltipTrigger>
                                    <TooltipContent>
                                        {`Synced with ${sourceTemplate.name}. Changes to the template show up here.`}
                                    </TooltipContent>
                                </Tooltip>
                            ) : null}
                        </span>
                    ) : null
                }
            />
        </div>
    )
}
