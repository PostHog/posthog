import { FacetOption } from 'lib/components/FacetRail/Facet'
import { FacetGroupItem, mergeSelectedIntoOptions } from 'lib/components/FacetRail/facetGroups'

import {
    PlatformAlertConfigurationSourceKindEnumApi,
    PlatformAlertFacetsApi,
    PlatformAlertsListParams,
    PlatformAlertsListStatus,
} from './generated/api.schemas'
import { PlatformAlertConfigurationStatus, SOURCE_KINDS, STATUS_LABELS } from './platformAlertFormat'

export type PlatformAlertFilterParam = 'source_kind' | 'status'

/** The values chosen in each facet, keyed by the list parameter that takes them. */
export type PlatformAlertFilters = Record<PlatformAlertFilterParam, string[]>

export const NO_PLATFORM_ALERT_FILTERS: PlatformAlertFilters = { source_kind: [], status: [] }

export interface PlatformAlertFacet extends FacetGroupItem {
    param: PlatformAlertFilterParam
    options: FacetOption[]
}

function facet(
    param: PlatformAlertFilterParam,
    title: string,
    values: { value: string; count: number }[],
    selected: string[],
    label: (value: string) => string | undefined
): PlatformAlertFacet {
    return {
        key: param,
        title,
        group: 'Alerts',
        param,
        // A chosen value with no alerts left drops out of the response, and needs its row to be cleared.
        options: mergeSelectedIntoOptions(
            values.map(({ value, count }) => ({ value, count, label: value })),
            selected
        ).map((option) => ({ ...option, label: label(option.value) ?? option.value })),
    }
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
        facet(
            'status',
            'State',
            facets.statuses,
            filters.status,
            (value) => STATUS_LABELS[value as PlatformAlertConfigurationStatus]
        ),
        facet(
            'source_kind',
            'Type',
            facets.source_kinds,
            filters.source_kind,
            (value) => SOURCE_KINDS[value as PlatformAlertConfigurationSourceKindEnumApi]?.label
        ),
    ]
}

/** The list request's filter parameters, leaving out each facet with nothing chosen. */
export function platformAlertsListFilterParams(filters: PlatformAlertFilters): Partial<PlatformAlertsListParams> {
    const [sourceKind] = filters.source_kind
    const [status] = filters.status
    return {
        ...(sourceKind ? { source_kind: sourceKind as PlatformAlertConfigurationSourceKindEnumApi } : {}),
        ...(status ? { status: status as PlatformAlertsListStatus } : {}),
    }
}
