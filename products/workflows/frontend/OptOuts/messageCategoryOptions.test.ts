import {
    DELETED_CATEGORY_REASON,
    KEPT_TRANSACTIONAL_CATEGORY_REASON,
    TRANSACTIONAL_WITHOUT_CATEGORY,
    chosenEmailCategory,
    emailCategoryOptions,
    emailCategoryValue,
} from './messageCategoryOptions'
import type { MessageCategory } from './optOutCategoriesLogic'

const news = { id: 'news', name: 'News', category_type: 'marketing' } as MessageCategory
const receipts = { id: 'receipts', name: 'Receipts', category_type: 'transactional' } as MessageCategory

describe('emailCategoryOptions', () => {
    it.each([
        [
            'offers no category and the marketing categories',
            undefined,
            [
                { label: 'No category', value: null },
                { label: 'News', value: 'news', disabledReason: undefined },
            ],
        ],
        [
            'keeps a stored transactional category as a disabled option',
            'receipts',
            [
                { label: 'No category', value: null },
                { label: 'News', value: 'news', disabledReason: undefined },
                { label: 'Receipts', value: 'receipts', disabledReason: KEPT_TRANSACTIONAL_CATEGORY_REASON },
            ],
        ],
        [
            'keeps a stored transactional step without a category as a disabled option',
            emailCategoryValue(null, 'transactional'),
            [
                { label: 'No category', value: null },
                { label: 'News', value: 'news', disabledReason: undefined },
                {
                    label: 'Transactional, no category',
                    value: TRANSACTIONAL_WITHOUT_CATEGORY,
                    disabledReason: KEPT_TRANSACTIONAL_CATEGORY_REASON,
                },
            ],
        ],
        [
            'keeps a stored deleted category as a disabled option',
            'gone',
            [
                { label: 'No category', value: null },
                { label: 'News', value: 'news', disabledReason: undefined },
                { label: 'Deleted category', value: 'gone', disabledReason: DELETED_CATEGORY_REASON },
            ],
        ],
    ])('%s', (_name, selected, expected) => {
        const options = emailCategoryOptions([news, receipts], selected)
        expect(options).toEqual(expected)
        expect(options.filter((option) => option.value === selected).every((option) => !!option.disabledReason)).toBe(
            true
        )
    })

    it.each([
        ['no category clears the stored category and type', null, { categoryId: null, categoryType: null }],
        ['a marketing category stores its type', 'news', { categoryId: 'news', categoryType: 'marketing' }],
        ['a category the list lacks stores no type', 'gone', { categoryId: 'gone', categoryType: null }],
    ])('choosing %s', (_name, choice, expected) => {
        expect(chosenEmailCategory([news, receipts], choice)).toEqual(expected)
    })
})
