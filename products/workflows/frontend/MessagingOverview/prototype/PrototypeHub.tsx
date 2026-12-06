// PROTOTYPE (throwaway, branch prototype/messaging-overview-v2 only).
// Round 2 of the unified Messaging hub on the real /messaging route: Option A's tabs, with two Overview layouts on
// `?variant=A1|A2` and `?open=drawer|modal|tab` for how a row opens its REAL scene (drawer by default).
import clsx from 'clsx'
import { useActions, useValues } from 'kea'

import { LemonBanner, LemonSkeleton } from '@posthog/lemon-ui'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { MessagingNewMenu } from '../MessagingNewMenu'
import { MessagingOnboarding } from '../MessagingOnboarding'
import { messagingOverviewLogic } from '../messagingOverviewLogic'
import { OpenMessageProvider } from './OpenMessage'
import { usePrototypeParams } from './prototypeParams'
import { PrototypeSwitcher } from './PrototypeSwitcher'
import { VariantA } from './VariantA'

function LoadError(): JSX.Element {
    const { loadOverview } = useActions(messagingOverviewLogic)
    return (
        <LemonBanner type="error" action={{ children: 'Try again', onClick: () => loadOverview() }}>
            Couldn't load your messages. Try again, and if it keeps happening contact support.
        </LemonBanner>
    )
}

function Body({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { variant } = usePrototypeParams()
    const { overviewFailed, overviewLoading, selectionPending } = useValues(messagingOverviewLogic)
    if (overviewFailed) {
        return <LoadError />
    }
    return (
        <div
            className={clsx('transition-opacity', (overviewLoading || selectionPending) && 'opacity-70')}
            aria-busy={overviewLoading || selectionPending}
            data-attr="messaging-overview"
            data-variant={variant}
        >
            <VariantA overview={overview} />
        </div>
    )
}

export function PrototypeHub(): JSX.Element {
    const { overview, overviewFailed, overviewEnabled, hasNoMessages } = useValues(messagingOverviewLogic)

    return (
        <OpenMessageProvider>
            <SceneContent className="pb-28">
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
                    <Body overview={overview} />
                )}
            </SceneContent>
            <PrototypeSwitcher />
        </OpenMessageProvider>
    )
}
