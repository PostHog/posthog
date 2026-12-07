import * as React from 'react'

import { Button } from './button'
import { cn } from './lib/utils'

const Breadcrumb = React.forwardRef<HTMLElement, React.ComponentProps<'nav'>>(function Breadcrumb(
    { className, ...props },
    ref
) {
    return (
        <nav
            ref={ref}
            aria-label="Breadcrumb"
            data-quill
            data-slot="breadcrumb"
            className={cn('flex min-w-0', className)}
            {...props}
        />
    )
})

const BreadcrumbList = React.forwardRef<HTMLOListElement, React.ComponentProps<'ol'>>(function BreadcrumbList(
    { className, ...props },
    ref
) {
    return (
        <ol
            ref={ref}
            data-slot="breadcrumb-list"
            className={cn(
                'm-0 flex min-w-0 list-none items-center gap-0.5 p-0 text-[length:var(--text-ui,0.8125rem)]',
                className
            )}
            {...props}
        />
    )
})

const BreadcrumbItem = React.forwardRef<HTMLLIElement, React.ComponentProps<'li'>>(function BreadcrumbItem(
    { className, ...props },
    ref
) {
    return (
        <li ref={ref} data-slot="breadcrumb-item" className={cn('flex min-w-0 items-center', className)} {...props} />
    )
})

const BreadcrumbLink = React.forwardRef<HTMLButtonElement, React.ComponentProps<typeof Button>>(function BreadcrumbLink(
    { className, ...props },
    ref
) {
    return (
        <Button
            ref={ref}
            data-slot="breadcrumb-link"
            className={cn('max-w-48 min-w-0 shrink text-muted-foreground hover:text-foreground', className)}
            {...props}
        />
    )
})

const BreadcrumbText = React.forwardRef<HTMLSpanElement, React.ComponentProps<'span'>>(function BreadcrumbText(
    { className, ...props },
    ref
) {
    return <span ref={ref} data-slot="breadcrumb-text" className={cn('min-w-0 truncate', className)} {...props} />
})

const BreadcrumbPage = React.forwardRef<HTMLSpanElement, React.ComponentProps<'span'>>(function BreadcrumbPage(
    { className, ...props },
    ref
) {
    return (
        <span
            ref={ref}
            aria-current="page"
            data-slot="breadcrumb-page"
            className={cn('flex h-7 min-w-0 items-center gap-1.5 px-2 font-medium text-foreground', className)}
            {...props}
        />
    )
})

const BreadcrumbSeparator = React.forwardRef<HTMLLIElement, React.ComponentProps<'li'>>(function BreadcrumbSeparator(
    { className, children, ...props },
    ref
) {
    return (
        <li
            ref={ref}
            role="presentation"
            aria-hidden
            data-slot="breadcrumb-separator"
            className={cn('flex shrink-0 items-center text-subtle-foreground', className)}
            {...props}
        >
            {children ?? '/'}
        </li>
    )
})

export {
    Breadcrumb,
    BreadcrumbItem,
    BreadcrumbLink,
    BreadcrumbList,
    BreadcrumbPage,
    BreadcrumbSeparator,
    BreadcrumbText,
}
