import type { LemonSelectOptionLeaf } from '@posthog/lemon-ui'

import { messagingCategoriesRetrieve } from 'products/messaging/frontend/generated/api'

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

// The category as the server has it now, under its canonical id. Django reads a UUID with or without hyphens, so
// both spellings can be stored. A missing or malformed id reads as no category. Other failures throw, so a copy
// never silently loses a category that people opted out of.
export async function currentMessageCategory(
    projectId: string,
    categoryId: string | null | undefined
): Promise<{ id: string; categoryType: string | null } | null> {
    // The stored id is raw step JSON, so it may not be a string. Django reads braced and URN UUIDs too.
    const hex =
        typeof categoryId === 'string'
            ? categoryId
                  .trim()
                  .replace(/^urn:uuid:/i, '')
                  .replace(/^\{(.*)\}$/, '$1')
                  .replace(/-/g, '')
            : ''
    if (!/^[0-9a-f]{32}$/i.test(hex)) {
        return null
    }
    const uuid = [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-')
    try {
        const category = await messagingCategoriesRetrieve(projectId, uuid)
        return { id: category.id, categoryType: category.category_type ?? null }
    } catch (error: any) {
        if (error?.status === 404) {
            return null
        }
        throw error
    }
}

export const DELETED_CATEGORY_REASON = 'This category was deleted. Choose another category.'

/** The fields an email step stores for a picker choice. "No category" clears both, so the step sends as marketing. */
export function chosenEmailCategory(
    categories: MessageCategory[],
    categoryId: string | null
): { categoryId: string | null; categoryType: string | null } {
    return {
        categoryId,
        categoryType: categoryId
            ? (categories.find((category) => category.id === categoryId)?.category_type ?? null)
            : null,
    }
}

/** The categories an email step can choose. Mirrors require_transactional_steps_allowed in
 * products/workflows/backend/services/transactional_steps.py: a client can keep a stored transactional
 * choice on a step, but can't choose one, so the stored one shows as a disabled option. */
export function emailCategoryOptions(
    categories: MessageCategory[],
    selected: string | null | undefined
): LemonSelectOptionLeaf<string | null>[] {
    const options: LemonSelectOptionLeaf<string | null>[] = [
        { label: 'No category', value: null },
        ...categories
            .filter((category) => category.category_type === 'marketing' || category.id === selected)
            .map((category) => ({
                label: category.name,
                value: category.id,
                disabledReason:
                    category.category_type === 'transactional' ? KEPT_TRANSACTIONAL_CATEGORY_REASON : undefined,
            })),
    ]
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
