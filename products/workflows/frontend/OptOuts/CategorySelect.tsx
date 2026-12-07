import { useValues } from 'kea'

import { LemonSelect, LemonSelectOptions } from '@posthog/lemon-ui'

import { emailCategoryOptions } from './messageCategoryOptions'
import { optOutCategoriesLogic } from './optOutCategoriesLogic'

export const CategorySelect = ({
    onChange,
    value,
    placeholder = 'Select message type',
    emailStep = false,
}: {
    onChange: (value: string | null) => void
    value?: string
    placeholder?: string
    /** Email steps choose marketing categories only. */
    emailStep?: boolean
}): JSX.Element => {
    const { categories, categoriesLoading } = useValues(optOutCategoriesLogic())
    const options: LemonSelectOptions<string | null> = emailStep
        ? [{ label: 'No category', value: null }, ...emailCategoryOptions(categories, value)]
        : [
              {
                  title: 'Marketing',
                  options: categories
                      .filter((category) => category.category_type === 'marketing')
                      .map((category) => ({
                          label: category.name,
                          value: category.id,
                      })),
              },
              {
                  title: 'Transactional',
                  options: categories
                      .filter((category) => category.category_type === 'transactional')
                      .map((category) => ({
                          label: category.name,
                          value: category.id,
                      })),
              },
          ]

    return (
        <LemonSelect
            size="small"
            type="tertiary"
            onChange={onChange}
            value={value}
            loading={categoriesLoading}
            disabledReason={
                !emailStep &&
                !categoriesLoading &&
                !categories.length &&
                'Configure message categories in the opt-outs section'
            }
            options={options}
            placeholder={placeholder}
        />
    )
}
