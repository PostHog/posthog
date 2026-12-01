import { HogFlow, isRowScopedTrigger } from '~/cdp/schema/hogflow'
import { hasPushActions } from '~/cdp/services/hogflows/hogflow-utils'
import type { PersonsManagerService } from '~/cdp/services/managers/persons-manager.service'
import { CyclotronJobInvocationHogFlow, CyclotronPerson } from '~/cdp/types'

export type HogFlowPersonLookup = {
    id: string
    kind: 'distinct_id' | 'person_id'
    forceFresh: boolean
    requiredProperties?: string[]
}

type PersonReader = Pick<PersonsManagerService, 'getCyclotronPerson'>

type HogFlowState = CyclotronJobInvocationHogFlow['state']

export const resolvesByRepointedPerson = (state: HogFlowState): boolean =>
    state.personIdRepointed === true && !!state.personId

export function hogFlowPersonLookup(hogFlow: HogFlow, state: HogFlowState): HogFlowPersonLookup | null {
    const isRowScoped = isRowScopedTrigger(hogFlow.trigger)
    const isAccountAudience =
        state.accountAudience === true ||
        (hogFlow.trigger?.type === 'batch' && hogFlow.trigger.filters?.audience_type === 'accounts')
    if (isRowScoped || isAccountAudience) {
        return null
    }
    const byRepointedPerson = resolvesByRepointedPerson(state)
    const id = byRepointedPerson ? state.personId : state.event.distinct_id || state.personId
    if (!id) {
        return null
    }
    return {
        id,
        kind: byRepointedPerson || !state.event.distinct_id ? 'person_id' : 'distinct_id',
        forceFresh: hasPushActions(hogFlow.actions) || state.currentAction?.eventMatched === true,
    }
}

function personForFlow(hogFlow: HogFlow, person: CyclotronPerson | null): CyclotronPerson | undefined {
    if (!person) {
        return undefined
    }
    return hogFlow.trigger?.type === 'api' ? { ...person, properties: {}, name: '' } : person
}

export async function loadHogFlowPerson(
    persons: PersonReader,
    hogFlow: HogFlow,
    lookup: HogFlowPersonLookup
): Promise<CyclotronPerson | undefined> {
    const person = await persons.getCyclotronPerson(hogFlow.team_id, lookup.id, lookup.kind, {
        forceFresh: lookup.forceFresh,
        requiredProperties: lookup.requiredProperties,
    })
    return personForFlow(hogFlow, person)
}
