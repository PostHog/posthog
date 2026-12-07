import type { LemonSelectOption } from '@posthog/lemon-ui'

import type { MessageCategory } from './optOutCategoriesLogic'

export const KEPT_TRANSACTIONAL_CATEGORY_REASON =
    'Workflows and broadcasts send marketing email. Send new transactional email with the transactional email API.'

/** The categories an email step can choose. Mirrors require_transactional_steps_allowed in
 * products/workflows/backend/services/transactional_steps.py: a client can keep a stored transactional
 * category on a step, but can't choose one, so the stored one shows as a disabled option. */
export function emailCategoryOptions(
    categories: MessageCategory[],
    selectedId: string | null | undefined
): LemonSelectOption<string>[] {
    return categories
        .filter((category) => category.category_type === 'marketing' || category.id === selectedId)
        .map((category) => ({
            label: category.name,
            value: category.id,
            disabledReason: category.category_type === 'transactional' ? KEPT_TRANSACTIONAL_CATEGORY_REASON : undefined,
        }))
}
