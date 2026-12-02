import { FacetOption } from 'lib/components/FacetRail/Facet'
import { FacetGroupItem, mergeSelectedIntoOptions } from 'lib/components/FacetRail/facetGroups'

import {
    PlatformAlertConfigurationSourceKindEnumApi,
    PlatformAlertFacetsApi,
    PlatformAlertsListParams,
} from './generated/api.schemas'
import { SOURCE_KINDS } from './platformAlertFormat'

export type PlatformAlertFilterParam = 'source_kind'

/** The values chosen in each facet, keyed by the list parameter that takes them. */
export type PlatformAlertFilters = Record<PlatformAlertFilterParam, string[]>

export const NO_PLATFORM_ALERT_FILTERS: PlatformAlertFilters = { source_kind: [] }

export interface PlatformAlertFacet extends FacetGroupItem {
    param: PlatformAlertFilterParam
    options: FacetOption[]
}

/** The rail's facets, in the order the list reads them. */
export function platformAlertFacets(
    facets: PlatformAlertFacetsApi | null,
    filters: PlatformAlertFilters
): PlatformAlertFacet[] {
    if (!facets) {
        return []
    }
    return [
        {
            key: 'source_kind',
            title: 'Type',
            group: 'Alerts',
            param: 'source_kind',
            // A chosen kind with no alerts left drops out of the response, and needs its row to be cleared.
            options: mergeSelectedIntoOptions(
                facets.source_kinds.map(({ value, count }) => ({ value, count, label: value })),
                filters.source_kind
            ).map((option) => ({
                ...option,
                label: SOURCE_KINDS[option.value as PlatformAlertConfigurationSourceKindEnumApi]?.label ?? option.value,
            })),
        },
    ]
}

/** The list request's filter parameters, leaving out each facet with nothing chosen. */
export function platformAlertsListFilterParams(filters: PlatformAlertFilters): Partial<PlatformAlertsListParams> {
    // The chosen values come from the facets response, which uses the list's own vocabularies.
    return Object.fromEntries(
        Object.entries(filters).filter(([, values]) => values.length > 0)
    ) as Partial<PlatformAlertsListParams>
}
