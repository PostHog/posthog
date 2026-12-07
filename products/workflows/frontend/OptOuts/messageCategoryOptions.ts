import type { LemonSelectOption } from '@posthog/lemon-ui'

import type { MessageCategory } from './optOutCategoriesLogic'

export const KEPT_TRANSACTIONAL_CATEGORY_REASON =
    'Workflows and broadcasts send marketing email. Send new transactional email with the transactional email API.'

export const TRANSACTIONAL_WITHOUT_CATEGORY = 'transactional-without-category'

export function emailCategoryValue(
    categoryId: string | null | undefined,
    categoryType: string | null | undefined
): string | null {
    return categoryId ?? (categoryType === 'transactional' ? TRANSACTIONAL_WITHOUT_CATEGORY : null)
}

/** The categories an email step can choose. Mirrors require_transactional_steps_allowed in
 * products/workflows/backend/services/transactional_steps.py: a client can keep a stored transactional
 * choice on a step, but can't choose one, so the stored one shows as a disabled option. */
export function emailCategoryOptions(
    categories: MessageCategory[],
    selected: string | null | undefined
): LemonSelectOption<string>[] {
    const options: LemonSelectOption<string>[] = categories
        .filter((category) => category.category_type === 'marketing' || category.id === selected)
        .map((category) => ({
            label: category.name,
            value: category.id,
            disabledReason: category.category_type === 'transactional' ? KEPT_TRANSACTIONAL_CATEGORY_REASON : undefined,
        }))
    if (selected === TRANSACTIONAL_WITHOUT_CATEGORY) {
        options.push({
            label: 'Transactional (no category)',
            value: TRANSACTIONAL_WITHOUT_CATEGORY,
            disabledReason: KEPT_TRANSACTIONAL_CATEGORY_REASON,
        })
    }
    return options
}
