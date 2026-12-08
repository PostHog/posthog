import { urls } from 'scenes/urls'

import type { CustomPropertyReferenceApi } from 'products/customer_analytics/frontend/generated/api.schemas'

export function customPropertyReferenceUrl(reference: CustomPropertyReferenceApi): string {
    return reference.type === 'feature_flag' ? urls.featureFlag(reference.id) : urls.workflow(reference.id, 'workflow')
}
