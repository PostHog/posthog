import {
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
    ])('%s', (_name, selected, expected) => {
        expect(emailCategoryOptions([news, receipts], selected)).toEqual(expected)
    })
})
