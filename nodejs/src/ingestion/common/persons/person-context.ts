import { DateTime } from 'luxon'

import { IngestionWarningsOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { PluginEvent, Properties } from '~/plugin-scaffold'
import { Team } from '~/types'

import type { MergeFoldPlan } from './person-merge-fold'
import { MergeMode } from './person-merge-types'
import { PersonsStoreForBatch } from './persons-store-for-batch'

/** Everything the person services need to know about one event. */
export class PersonContext {
    public readonly eventProperties: Properties
    public updateIsIdentified: boolean = false

    constructor(
        public readonly event: PluginEvent,
        public readonly team: Team,
        public readonly distinctId: string,
        public readonly timestamp: DateTime,
        public readonly outputs: IngestionOutputs<IngestionWarningsOutput>,
        public readonly personStore: PersonsStoreForBatch,
        public readonly mergeMode: MergeMode,
        public readonly updateAllProperties: boolean = false, // When true, all property changes trigger person updates
        public readonly shouldUpdateLastSeenAt: boolean = false,
        /** Fold plan shared by this event's consecutive $identify run; see person-merge-fold.ts. */
        public readonly mergeFoldPlan?: MergeFoldPlan,
        /** The personhog identity service publishes the merge verdict warnings it settles, so this consumer must not. */
        public readonly identityEmitsMergeWarnings: boolean = false,
        /** Per-batch wall-clock budget for re-sending merges the backend refused before they ran; 0 escalates at once. */
        public readonly mergeResendWaitMs: number = 0
    ) {
        this.eventProperties = event.properties!
    }
}
