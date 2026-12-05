import { useState } from 'react'

import { IconArrowLeft, IconPlus } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { MessagingChannels } from './MessagingChannels'
import { MessagingHealthSummary } from './MessagingHealthSummary'

export function MessagingHealthCard({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const [showChannels, setShowChannels] = useState(false)

    return (
        <section
            className="flex min-w-0 flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-overview-health-card"
        >
            {showChannels ? (
                <>
                    <LemonButton
                        size="xsmall"
                        type="tertiary"
                        icon={<IconArrowLeft />}
                        className="self-start"
                        onClick={() => setShowChannels(false)}
                        data-attr="messaging-overview-back-to-health"
                    >
                        Messaging health
                    </LemonButton>
                    <MessagingChannels />
                </>
            ) : (
                <>
                    <MessagingHealthSummary health={overview.health} totals={overview.totals} />
                    <div className="flex flex-wrap gap-2">
                        <LemonButton
                            size="small"
                            type="secondary"
                            onClick={() => setShowChannels(true)}
                            data-attr="messaging-overview-view-channels"
                        >
                            View channels
                        </LemonButton>
                        <LemonButton
                            size="small"
                            type="tertiary"
                            icon={<IconPlus />}
                            to={urls.workflows('channels')}
                            data-attr="messaging-overview-add-channel"
                        >
                            Add channel
                        </LemonButton>
                    </div>
                </>
            )}
        </section>
    )
}
