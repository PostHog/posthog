import { Card, cn } from '@posthog/quill'

import { QuillTablePagination } from 'lib/components/QuillTablePagination/QuillTablePagination'

export interface QuillPagedTableCardProps {
    loading: boolean
    currentPage: number
    pageSize: number
    total: number
    onPageChange: (page: number) => void
    dataAttr?: string
    children: JSX.Element
}

/** A quill card holding one table, dimmed while it reloads, with pagination once rows span pages. */
export function QuillPagedTableCard({
    loading,
    currentPage,
    pageSize,
    total,
    onPageChange,
    dataAttr,
    children,
}: QuillPagedTableCardProps): JSX.Element {
    return (
        <Card size="sm" flush className="pt-0">
            <div className={cn('transition-opacity', loading && 'opacity-60')} aria-busy={loading} data-attr={dataAttr}>
                {children}
            </div>
            {total > pageSize && pageSize > 0 && (
                <QuillTablePagination
                    currentPage={currentPage}
                    pageCount={Math.ceil(total / pageSize)}
                    pageSize={pageSize}
                    total={total}
                    onPageChange={onPageChange}
                />
            )}
        </Card>
    )
}
