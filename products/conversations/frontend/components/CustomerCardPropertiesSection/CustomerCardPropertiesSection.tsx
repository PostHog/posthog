import { useActions, useValues } from 'kea'

import { LemonCard } from '@posthog/lemon-ui'

import { PropertySelect } from 'lib/components/PropertySelect/PropertySelect'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'

import { SceneSection } from '~/layout/scenes/components/SceneSection'

import {
    MAX_CUSTOMER_CARD_PERSON_PROPERTY_KEYS,
    supportSettingsLogic,
} from '../../scenes/settings/supportSettingsLogic'

export function CustomerCardPropertiesSection(): JSX.Element {
    const { customerCardPersonPropertyKeys, customerCardPersonPropertiesSaving } = useValues(supportSettingsLogic)
    const { setCustomerCardPersonPropertyKeys } = useActions(supportSettingsLogic)

    const atLimit = customerCardPersonPropertyKeys.length >= MAX_CUSTOMER_CARD_PERSON_PROPERTY_KEYS

    return (
        <SceneSection
            title="Customer card properties"
            titleSize="sm"
            className="my-8"
            description="Show these person properties on the Customer card in a ticket's sidebar, so agents can triage without opening the person page. Drag to reorder."
        >
            <LemonCard hoverEffect={false} className="flex flex-col gap-y-2 max-w-[800px] px-4 py-3">
                <PropertySelect
                    taxonomicFilterGroup={TaxonomicFilterGroupType.PersonProperties}
                    sortable
                    selectedProperties={customerCardPersonPropertyKeys}
                    onChange={setCustomerCardPersonPropertyKeys}
                    addText="Add property"
                    disabledReason={
                        customerCardPersonPropertiesSaving
                            ? 'Saving selected properties'
                            : atLimit
                              ? `Showing the maximum of ${MAX_CUSTOMER_CARD_PERSON_PROPERTY_KEYS} properties`
                              : undefined
                    }
                />
            </LemonCard>
        </SceneSection>
    )
}
