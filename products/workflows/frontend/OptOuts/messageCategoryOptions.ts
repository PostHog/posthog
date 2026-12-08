import type { LemonSelectOptionLeaf } from '@posthog/lemon-ui'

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

// Broadcast email is marketing, so a copy keeps a category only while that category is marketing. The saved
// type can be missing on older broadcasts, or stale after someone changed the category.
export function copiedEmailCategory(
    categoryId: string | null | undefined,
    currentType: string | null | undefined
): { messageCategoryId: string | null; messageCategoryType: 'marketing' | null } {
    return categoryId && currentType === 'marketing'
        ? { messageCategoryId: categoryId, messageCategoryType: 'marketing' }
        : { messageCategoryId: null, messageCategoryType: null }
}

export const DELETED_CATEGORY_REASON = 'This category was deleted. Choose another category.'

/** The categories an email step can choose. Mirrors require_transactional_steps_allowed in
 * products/workflows/backend/services/transactional_steps.py: a client can keep a stored transactional
 * choice on a step, but can't choose one, so the stored one shows as a disabled option. */
export function emailCategoryOptions(
    categories: MessageCategory[],
    selected: string | null | undefined
): LemonSelectOptionLeaf<string | null>[] {
    const options: LemonSelectOptionLeaf<string | null>[] = categories
        .filter((category) => category.category_type === 'marketing' || category.id === selected)
        .map((category) => ({
            label: category.name,
            value: category.id,
            disabledReason: category.category_type === 'transactional' ? KEPT_TRANSACTIONAL_CATEGORY_REASON : undefined,
        }))
    if (selected === TRANSACTIONAL_WITHOUT_CATEGORY) {
        options.push({
            label: 'Transactional, no category',
            value: TRANSACTIONAL_WITHOUT_CATEGORY,
            disabledReason: KEPT_TRANSACTIONAL_CATEGORY_REASON,
        })
    } else if (selected && categories.length && !categories.some((category) => category.id === selected)) {
        options.push({ label: 'Deleted category', value: selected, disabledReason: DELETED_CATEGORY_REASON })
    }
    return options
}
