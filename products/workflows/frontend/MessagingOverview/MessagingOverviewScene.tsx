import clsx from 'clsx'
import { useActions, useValues } from 'kea'

import { LemonBanner, LemonSkeleton } from '@posthog/lemon-ui'

import { Scene, SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { ProductKey } from '~/queries/schema/schema-general'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { useMessagingSurfaceArrival } from '../useMessagingSurfaceArrival'
import { MessagingHealthCard } from './MessagingHealthCard'
import { MessagingMessagesTable } from './MessagingMessagesTable'
import { MessagingNewMenu } from './MessagingNewMenu'
import { MessagingOnboarding } from './MessagingOnboarding'
import { messagingOverviewLogic } from './messagingOverviewLogic'
import { MessagingOverviewToolbar } from './MessagingOverviewToolbar'
import { MessagingPeek } from './MessagingPeek'
import { MessagingSentChart } from './MessagingSentChart'
import { MessagingSpotlight } from './MessagingSpotlight'
import { PrototypeHub } from './prototype/PrototypeHub'
import { PROTOTYPE_ENABLED } from './prototype/prototypeParams'

export const scene: SceneExport = {
    component: MessagingOverviewScene,
    logic: messagingOverviewLogic,
    productKey: ProductKey.WORKFLOWS,
}

function LoadError(): JSX.Element {
    const { loadOverview } = useActions(messagingOverviewLogic)
    return (
        <LemonBanner
            type="error"
            action={{ children: 'Try again', onClick: () => loadOverview(), 'data-attr': 'messaging-overview-retry' }}
        >
            Couldn't load your messages. Try again, and if it keeps happening contact support.
        </LemonBanner>
    )
}

function OverviewBody({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { overviewFailed, overviewLoading, selectionPending } = useValues(messagingOverviewLogic)
    return (
        <div className="flex flex-col gap-4" data-attr="messaging-overview">
            <MessagingOverviewToolbar options={overview.filter_options} />
            {overviewFailed ? (
                <LoadError />
            ) : (
                <div
                    className={clsx(
                        'flex flex-col gap-4 transition-opacity',
                        (overviewLoading || selectionPending) && 'opacity-50'
                    )}
                    aria-busy={overviewLoading || selectionPending}
                    data-attr="messaging-overview-results"
                >
                    <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-3">
                        <div className="min-w-0 @min-[64rem]/main-content:col-span-2">
                            <MessagingSentChart overview={overview} />
                        </div>
                        <MessagingHealthCard overview={overview} />
                    </div>
                    <MessagingSpotlight overview={overview} />
                    <MessagingMessagesTable overview={overview} />
                </div>
            )}
            <MessagingPeek />
        </div>
    )
}

export function MessagingOverviewScene(): JSX.Element {
    const { overview, overviewFailed, overviewEnabled, hasNoMessages } = useValues(messagingOverviewLogic)
    useMessagingSurfaceArrival(Scene.MessagingOverview, 'overview', overviewEnabled)

    if (PROTOTYPE_ENABLED) {
        return <PrototypeHub />
    }

    return (
        <SceneContent>
            <SceneTitleSection
                name="Messaging"
                description="Everything you send to people, and how it lands"
                resourceType={{ type: 'broadcasts' }}
                actions={<MessagingNewMenu />}
            />
            {!overviewEnabled ? null : overview === null ? (
                overviewFailed ? (
                    <LoadError />
                ) : (
                    <div className="flex flex-col gap-4">
                        <LemonSkeleton className="h-8 w-80" />
                        <LemonSkeleton className="h-72 w-full" />
                        <LemonSkeleton className="h-64 w-full" />
                    </div>
                )
            ) : hasNoMessages ? (
                <MessagingOnboarding />
            ) : (
                <OverviewBody overview={overview} />
            )}
        </SceneContent>
    )
}
