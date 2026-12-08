import { useValues } from 'kea'

import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { getProjectEventExistence } from 'lib/utils/getAppContext'

import { groupsModel } from '~/models/groupsModel'

/** What the replay filter search offers, in the order its categories show. */
export function useReplayTaxonomicGroupTypes(allowReplayHogQLFilters: boolean): TaxonomicFilterGroupType[] {
    const { groupsTaxonomicTypes } = useValues(groupsModel)
    const { hasPageview, hasScreen } = getProjectEventExistence()

    return [
        TaxonomicFilterGroupType.SuggestedFilters,
        TaxonomicFilterGroupType.Replay,
        TaxonomicFilterGroupType.ReplaySavedFilters,
        TaxonomicFilterGroupType.Events,
        TaxonomicFilterGroupType.EventProperties,
        TaxonomicFilterGroupType.Actions,
        TaxonomicFilterGroupType.Cohorts,
        TaxonomicFilterGroupType.EventFeatureFlags,
        TaxonomicFilterGroupType.PersonProperties,
        TaxonomicFilterGroupType.SessionProperties,
        ...groupsTaxonomicTypes,
        ...(hasPageview ? [TaxonomicFilterGroupType.PageviewUrls] : []),
        ...(hasScreen ? [TaxonomicFilterGroupType.Screens] : []),
        TaxonomicFilterGroupType.EmailAddresses,
        TaxonomicFilterGroupType.AutocaptureEvents,
        ...(allowReplayHogQLFilters ? [TaxonomicFilterGroupType.HogQLExpression] : []),
    ]
}
