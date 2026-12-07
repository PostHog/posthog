import {
    DELETED_CATEGORY_REASON,
    KEPT_TRANSACTIONAL_CATEGORY_REASON,
    TRANSACTIONAL_WITHOUT_CATEGORY,
    emailCategoryOptions,
    emailCategoryValue,
} from './messageCategoryOptions'
import type { MessageCategory } from './optOutCategoriesLogic'

const news = { id: 'news', name: 'News', category_type: 'marketing' } as MessageCategory
const receipts = { id: 'receipts', name: 'Receipts', category_type: 'transactional' } as MessageCategory

describe('emailCategoryOptions', () => {
    it.each([
        ['offers only marketing categories', undefined, [{ label: 'News', value: 'news', disabledReason: undefined }]],
        [
            'keeps a stored transactional category as a disabled option',
            'receipts',
            [
                { label: 'News', value: 'news', disabledReason: undefined },
                { label: 'Receipts', value: 'receipts', disabledReason: KEPT_TRANSACTIONAL_CATEGORY_REASON },
            ],
        ],
        [
            'keeps a stored transactional step without a category as a disabled option',
            emailCategoryValue(null, 'transactional'),
            [
                { label: 'News', value: 'news', disabledReason: undefined },
                {
                    label: 'Transactional (no category)',
                    value: TRANSACTIONAL_WITHOUT_CATEGORY,
                    disabledReason: KEPT_TRANSACTIONAL_CATEGORY_REASON,
                },
            ],
        ],
        [
            'keeps a stored deleted category as a disabled option',
            'gone',
            [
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
})
