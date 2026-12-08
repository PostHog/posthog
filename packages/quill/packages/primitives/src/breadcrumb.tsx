import * as React from 'react'

import { Button } from './button'
import { cn } from './lib/utils'

const BreadcrumbCollapsedContext = React.createContext(false)
const BreadcrumbTextHiddenContext = React.createContext(false)

/** Sets `collapsed` for every `Breadcrumb` inside that does not set its own, such as from a page header's width. */
const BreadcrumbCollapsedProvider = BreadcrumbCollapsedContext.Provider

export interface BreadcrumbProps extends React.ComponentProps<'nav'> {
    /** Each `collapsible` crumb shows only its icon, with its words in a tooltip. Other crumbs do not change. */
    collapsed?: boolean
}

const Breadcrumb = React.forwardRef<HTMLElement, BreadcrumbProps>(function Breadcrumb(
    { className, collapsed, ...props },
    ref
) {
    const inherited = React.useContext(BreadcrumbCollapsedContext)
    return (
        <BreadcrumbCollapsedContext.Provider value={collapsed ?? inherited}>
            <nav
                ref={ref}
                aria-label="Breadcrumb"
                data-quill
                data-slot="breadcrumb"
                className={cn('flex min-w-0', className)}
                {...props}
            />
        </BreadcrumbCollapsedContext.Provider>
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
        <li
            ref={ref}
            data-slot="breadcrumb-item"
            // A folded link keeps its icon's width, so its item must not shrink under it and cover the separator.
            className={cn('flex min-w-0 items-center has-data-folded:shrink-0', className)}
            {...props}
        />
    )
})

export interface BreadcrumbLinkProps extends React.ComponentProps<typeof Button> {
    /** Shows only the icon while the `Breadcrumb` is `collapsed`. A crumb without an icon keeps its words. */
    collapsible?: boolean
}

const BreadcrumbLink = React.forwardRef<HTMLButtonElement, BreadcrumbLinkProps>(function BreadcrumbLink(
    { className, children, size, tooltip, collapsible = false, ...props },
    ref
) {
    const collapsed = React.useContext(BreadcrumbCollapsedContext)
    const parts = React.Children.toArray(children)
    const text = parts.find(
        (child): child is React.ReactElement<React.ComponentProps<'span'>> =>
            React.isValidElement(child) && child.type === BreadcrumbText
    )
    const folded =
        collapsible && collapsed && !!text && parts.some((child) => React.isValidElement(child) && child !== text)
    return (
        <Button
            ref={ref}
            data-slot="breadcrumb-link"
            data-folded={folded || undefined}
            size={folded ? 'icon' : size}
            tooltip={folded ? (tooltip ?? text.props.children) : tooltip}
            className={cn(
                'max-w-48 min-w-0 shrink text-muted-foreground hover:text-foreground',
                folded && 'shrink-0',
                className
            )}
            {...props}
        >
            <BreadcrumbTextHiddenContext.Provider value={folded}>{children}</BreadcrumbTextHiddenContext.Provider>
        </Button>
    )
})

const BreadcrumbText = React.forwardRef<HTMLSpanElement, React.ComponentProps<'span'>>(function BreadcrumbText(
    { className, ...props },
    ref
) {
    const hidden = React.useContext(BreadcrumbTextHiddenContext)
    return (
        <span
            ref={ref}
            data-slot="breadcrumb-text"
            className={cn(hidden ? 'sr-only' : 'min-w-0 truncate', className)}
            {...props}
        />
    )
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
    BreadcrumbCollapsedProvider,
    BreadcrumbItem,
    BreadcrumbLink,
    BreadcrumbList,
    BreadcrumbPage,
    BreadcrumbSeparator,
    BreadcrumbText,
}
