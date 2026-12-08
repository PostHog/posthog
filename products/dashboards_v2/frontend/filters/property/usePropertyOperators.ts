import { useValues } from 'kea'

import { propertyDefinitionsModel } from '~/models/propertyDefinitionsModel'
import { PropertyDefinitionType } from '~/types'

import type { PropertyFilterConfig } from './propertyFilterSpec'
import { COHORT_OPERATORS, type OperatorOption, operatorsFor } from './propertyOperators'

export function usePropertyOperators({ key, source }: PropertyFilterConfig): OperatorOption[] {
    const { describeProperty } = useValues(propertyDefinitionsModel)
    if (source === 'cohort') {
        return COHORT_OPERATORS
    }
    return operatorsFor(
        describeProperty(key, source === 'person' ? PropertyDefinitionType.Person : PropertyDefinitionType.Event)
    )
}
