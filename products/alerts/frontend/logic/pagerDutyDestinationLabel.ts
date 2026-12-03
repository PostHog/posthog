import { HogFunctionType } from '~/types'

// The integration key is a secret input, so the API never returns it. The name's destination
// segment carries the key's tail and is what tells two PagerDuty destinations apart.
export function pagerDutyDestinationLabel(hogFunction: Pick<HogFunctionType, 'name'>): string | undefined {
    return hogFunction.name?.split(' → ').pop()
}
