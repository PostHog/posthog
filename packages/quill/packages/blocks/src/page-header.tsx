import { EllipsisVerticalIcon } from 'lucide-react'
import * as React from 'react'

import {
    Button,
    cn,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    Tabs,
    TabsList,
    TabsScroller,
} from '@posthog/quill-primitives'

// One height per row: 28px controls in the title row and 24px controls in the tab row, whatever size a caller passed.
// An icon-only button stays square. Tailwind reads class names from the source text, so these stay written out whole.
const TITLE_ROW_CONTROLS =
    '[&_:is([data-slot=button],[data-slot=toggle],[data-slot=toggle-group-item],[data-slot=select-trigger])]:h-7 [&_[data-slot=button][data-size^=icon]]:w-7'
const TAB_ROW_CONTROLS =
    '[&_:is([data-slot=button],[data-slot=toggle],[data-slot=toggle-group-item],[data-slot=select-trigger])]:h-6 [&_[data-slot=button][data-size^=icon]]:w-6'

const COMPACT = cn(
    '@max-3xl/page-header:[&_[data-slot=breadcrumb-link]:has(svg)_[data-slot=breadcrumb-text]]:sr-only',
    '@max-3xl/page-header:[&_[data-slot=searchable-menubar-trigger]]:hidden',
    '@max-3xl/page-header:[&_[data-slot=searchable-menubar-fold]]:flex'
)
const NARROW = '@max-[36rem]/page-header:[&_[data-slot=searchable-menubar-fold-label]]:sr-only'

export const PageHeader = React.forwardRef<HTMLElement, React.ComponentProps<'header'>>(function PageHeader(
    { className, ...props },
    ref
) {
    return (
        <header
            ref={ref}
            data-quill
            data-slot="page-header"
            className={cn('@container/page-header flex flex-col border-b', COMPACT, NARROW, className)}
            {...props}
        />
    )
})

export const PageHeaderTitleRow = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(
    function PageHeaderTitleRow({ className, ...props }, ref) {
        return (
            <div
                ref={ref}
                data-slot="page-header-title-row"
                className={cn('flex h-10.5 min-w-0 items-center gap-1 px-4', className)}
                {...props}
            />
        )
    }
)

export const PageHeaderTitle = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function PageHeaderTitle(
    { className, ...props },
    ref
) {
    return (
        <div
            ref={ref}
            data-slot="page-header-title"
            className={cn('flex min-w-0 items-center gap-0.5', className)}
            {...props}
        />
    )
})

export const PageHeaderMenus = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function PageHeaderMenus(
    { className, ...props },
    ref
) {
    return (
        <div
            ref={ref}
            data-slot="page-header-menus"
            className={cn('ms-1 flex shrink-0 items-center @max-[36rem]/page-header:ms-auto', className)}
            {...props}
        />
    )
})

export const PageHeaderActions = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(
    function PageHeaderActions({ className, ...props }, ref) {
        return (
            <div
                ref={ref}
                data-slot="page-header-actions"
                className={cn(
                    'ms-auto flex shrink-0 items-center gap-1',
                    TITLE_ROW_CONTROLS,
                    '@max-[36rem]/page-header:[&>:not(:last-child)]:hidden',
                    '@max-[36rem]/page-header:[[data-slot=page-header-menus]~&]:ms-0',
                    className
                )}
                {...props}
            />
        )
    }
)

export const PageHeaderDescription = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(
    function PageHeaderDescription({ className, ...props }, ref) {
        return (
            <div
                ref={ref}
                data-slot="page-header-description"
                // The title row keeps its own 7px of space below, so this pulls up to leave 2px between the lines.
                className={cn('-mt-1.25 flex h-7.5 min-w-0 items-center px-4 pb-1.5', className)}
                {...props}
            />
        )
    }
)

export const PageHeaderTabRow = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function PageHeaderTabRow(
    { className, ...props },
    ref
) {
    return (
        <div
            ref={ref}
            data-slot="page-header-tab-row"
            className={cn('flex h-9.5 min-w-0 items-center gap-2 border-t px-4', className)}
            {...props}
        />
    )
})

export type PageHeaderTabsProps = Omit<React.ComponentProps<typeof Tabs>, 'orientation'>

export const PageHeaderTabs = React.forwardRef<HTMLDivElement, PageHeaderTabsProps>(function PageHeaderTabs(
    { className, children, ...props },
    ref
) {
    return (
        <Tabs ref={ref} data-slot="page-header-tabs" className={cn('me-auto min-w-0', className)} {...props}>
            <TabsScroller>
                <TabsList variant="line" className="h-9.5">
                    {children}
                </TabsList>
            </TabsScroller>
        </Tabs>
    )
})

export const PageHeaderValues = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function PageHeaderValues(
    { className, ...props },
    ref
) {
    return (
        <div
            ref={ref}
            data-slot="page-header-values"
            className={cn('flex shrink-0 items-center gap-1', TAB_ROW_CONTROLS, className)}
            {...props}
        />
    )
})

const TabActionsMenuContext = React.createContext(false)

export interface PageHeaderTabActionsProps extends React.ComponentProps<'div'> {
    menuLabel?: string
}

export const PageHeaderTabActions = React.forwardRef<HTMLDivElement, PageHeaderTabActionsProps>(
    function PageHeaderTabActions({ className, children, menuLabel = 'More actions', ...props }, ref) {
        const menuItems = React.Children.toArray(children).filter(
            (child) => React.isValidElement(child) && child.type === PageHeaderAction
        )
        return (
            <div
                ref={ref}
                data-slot="page-header-tab-actions"
                className={cn(
                    'flex shrink-0 items-center gap-1',
                    TAB_ROW_CONTROLS,
                    "[[data-slot=page-header-values]~&]:before:me-1 [[data-slot=page-header-values]~&]:before:h-4 [[data-slot=page-header-values]~&]:before:w-px [[data-slot=page-header-values]~&]:before:bg-border [[data-slot=page-header-values]~&]:before:content-['']",
                    className
                )}
                {...props}
            >
                <div className="flex items-center gap-1 @max-[36rem]/page-header:hidden">{children}</div>
                {menuItems.length > 0 && (
                    <div className="hidden @max-[36rem]/page-header:flex">
                        <DropdownMenu>
                            <DropdownMenuTrigger render={<Button size="icon-sm" aria-label={menuLabel} />}>
                                <EllipsisVerticalIcon />
                            </DropdownMenuTrigger>
                            <DropdownMenuContent align="end">
                                <TabActionsMenuContext.Provider value={true}>
                                    {menuItems}
                                </TabActionsMenuContext.Provider>
                            </DropdownMenuContent>
                        </DropdownMenu>
                    </div>
                )}
            </div>
        )
    }
)

export interface PageHeaderActionProps {
    label: string
    icon?: React.ReactNode
    onClick?: () => void
    variant?: 'default' | 'outline' | 'primary' | 'destructive'
    disabledReason?: string | null
    'data-attr'?: string
}

export function PageHeaderAction({
    label,
    icon,
    onClick,
    variant = 'outline',
    disabledReason,
    'data-attr': dataAttr,
}: PageHeaderActionProps): React.ReactElement {
    const inMenu = React.useContext(TabActionsMenuContext)
    if (inMenu) {
        return (
            <DropdownMenuItem
                variant={variant === 'destructive' ? 'destructive' : 'default'}
                disabledReason={disabledReason}
                onClick={() => onClick?.()}
                data-attr={dataAttr}
            >
                {icon}
                {label}
            </DropdownMenuItem>
        )
    }
    return (
        <Button
            size="sm"
            variant={variant}
            disabledReason={disabledReason}
            onClick={() => onClick?.()}
            data-attr={dataAttr}
        >
            {icon}
            {label}
        </Button>
    )
}
