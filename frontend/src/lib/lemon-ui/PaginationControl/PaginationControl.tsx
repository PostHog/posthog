import './PaginationControl.scss'

import clsx from 'clsx'

import { IconChevronLeft, IconChevronRight } from '@posthog/icons'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonSelect } from 'lib/lemon-ui/LemonSelect'

import { getPaginationNavigation } from './paginationNavigation'
import { PaginationState } from './types'

export interface PaginationControlProps<T> extends PaginationState<T> {
    nouns?: [string, string]
    bordered?: boolean
}

export function PaginationControl<T>({
    nouns = ['entry', 'entries'],
    bordered = false,
    ...state
}: PaginationControlProps<T>): JSX.Element | null {
    const { pagination, pageCount, currentPage, setCurrentPage } = state
    const { isPreviousAvailable, isNextAvailable, showPagination, goToPrevious, goToNext, summary } =
        getPaginationNavigation(state, nouns)

    return showPagination ? (
        <div className={clsx('PaginationControl', bordered && 'PaginationControl--bordered')}>
            <span>{summary}</span>
            {pagination && !pagination.controlled && pagination.showPageSelector && pageCount && currentPage ? (
                <LemonSelect
                    size="small"
                    aria-label="Go to page"
                    data-attr="pagination-go-to-page"
                    value={currentPage}
                    onChange={setCurrentPage}
                    options={Array.from({ length: pageCount }, (_, index) => ({
                        value: index + 1,
                        label: `Page ${index + 1} of ${pageCount}`,
                    }))}
                />
            ) : null}
            <LemonButton
                icon={<IconChevronLeft />}
                aria-label="Previous page"
                disabledReason={!isPreviousAvailable ? 'No previous page' : undefined}
                size="small"
                onClick={goToPrevious}
            />
            <LemonButton
                icon={<IconChevronRight />}
                aria-label="Next page"
                disabledReason={!isNextAvailable ? 'No next page' : undefined}
                size="small"
                onClick={goToNext}
            />
        </div>
    ) : null
}
