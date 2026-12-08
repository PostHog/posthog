import { EllipsisVerticalIcon } from 'lucide-react'
import * as React from 'react'

import { SearchableMenubar, type SearchableMenubarProps } from '@posthog/quill-components'
import {
    BreadcrumbCollapsedProvider,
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

type Fold = 'none' | 'menus' | 'narrow'

const FOLD_MENUS_BELOW = 768
const FOLD_NARROW_BELOW = 576

function foldFor(width: number): Fold {
    if (width < FOLD_NARROW_BELOW) {
        return 'narrow'
    }
    return width < FOLD_MENUS_BELOW ? 'menus' : 'none'
}

const FoldContext = React.createContext<Fold>('none')

// A caller may group actions in a fragment, such as a conditional pair. The fold picks actions one by one, so it
// unwraps fragments first, or a fragment would fold or stay as a single action.
function actionList(children: React.ReactNode, keyPrefix = ''): React.ReactNode[] {
    return React.Children.toArray(children).flatMap((child) => {
        if (!React.isValidElement<{ children?: React.ReactNode }>(child)) {
            return [child]
        }
        const key = `${keyPrefix}${String(child.key)}`
        return child.type === React.Fragment
            ? actionList(child.props.children, key)
            : [React.cloneElement(child, { key })]
    })
}

export const PageHeader = React.forwardRef<HTMLElement, React.ComponentProps<'header'>>(function PageHeader(
    { className, ...props },
    ref
) {
    const [element, setElement] = React.useState<HTMLElement | null>(null)
    const [fold, setFold] = React.useState<Fold>('none')
    const setRef = React.useCallback(
        (node: HTMLElement | null) => {
            setElement(node)
            if (typeof ref === 'function') {
                ref(node)
            } else if (ref) {
                ref.current = node
            }
        },
        [ref]
    )

    // It measures its own width before paint, so it folds the same way beside a side panel and never flashes unfolded.
    React.useLayoutEffect(() => {
        if (!element) {
            return
        }
        const measure = (): void => setFold(foldFor(element.getBoundingClientRect().width))
        measure()
        const observer = new ResizeObserver(measure)
        observer.observe(element)
        return () => observer.disconnect()
    }, [element])

    return (
        <FoldContext.Provider value={fold}>
            <header
                ref={setRef}
                data-quill
                data-slot="page-header"
                data-fold={fold}
                className={cn('flex flex-col border-b', className)}
                {...props}
            />
        </FoldContext.Provider>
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
    const fold = React.useContext(FoldContext)
    return (
        <BreadcrumbCollapsedProvider value={fold !== 'none'}>
            <div
                ref={ref}
                data-slot="page-header-title"
                className={cn('flex min-w-0 items-center gap-0.5', fold === 'narrow' && 'me-auto', className)}
                {...props}
            />
        </BreadcrumbCollapsedProvider>
    )
})

export type PageHeaderMenusProps = Omit<SearchableMenubarProps, 'folded'>

export const PageHeaderMenus = React.forwardRef<HTMLDivElement, PageHeaderMenusProps>(function PageHeaderMenus(
    { className, ...props },
    ref
) {
    const fold = React.useContext(FoldContext)
    return (
        <SearchableMenubar
            ref={ref}
            folded={fold === 'narrow' ? 'icon' : fold === 'menus'}
            className={cn('shrink-0', fold !== 'narrow' && 'ms-1', className)}
            {...props}
        />
    )
})

export const PageHeaderActions = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(
    function PageHeaderActions({ className, children, ...props }, ref) {
        const fold = React.useContext(FoldContext)
        const actions = actionList(children)
        return (
            <div
                ref={ref}
                data-slot="page-header-actions"
                className={cn('flex shrink-0 items-center gap-1', fold !== 'narrow' && 'ms-auto', className)}
                {...props}
            >
                {fold === 'narrow' ? actions.slice(-1) : actions}
            </div>
        )
    }
)

export const PageHeaderDescription = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(
    function PageHeaderDescription({ className, ...props }, ref) {
        return (
            <div
                ref={ref}
                data-slot="page-header-description"
                // The title row keeps its own 7px of space below, so this pulls up to leave 2px between the lines. The
                // 17px start puts the text, which sits 7px inside its box, on the 24px line of the crumb icon and tabs.
                className={cn('-mt-1.25 flex h-7.5 min-w-0 items-center ps-4.25 pe-4 pb-1.5', className)}
                {...props}
            />
        )
    }
)

export const PageHeaderFacts = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function PageHeaderFacts(
    { className, ...props },
    ref
) {
    return (
        <div
            ref={ref}
            data-slot="page-header-facts"
            // The description's line, with the first fact on the 24px line of the crumb icon and tabs. A fact that does
            // not fit wraps to a second line, which the fixed height hides, so each fact shows whole or not at all.
            className={cn(
                '-mt-1.25 flex h-7.5 min-w-0 flex-wrap content-start items-center gap-x-1.5 gap-y-3 overflow-hidden ps-6 pe-4 pt-1 pb-1.5',
                className
            )}
            {...props}
        />
    )
})

export const PageHeaderTabRow = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function PageHeaderTabRow(
    { className, ...props },
    ref
) {
    return (
        <div
            ref={ref}
            data-slot="page-header-tab-row"
            // The tab list adds 3px and a tab 7px, so the 14px start puts the first label on the 24px line.
            className={cn('flex h-9.5 min-w-0 items-center gap-2 border-t ps-3.5 pe-4', className)}
            {...props}
        />
    )
})

export type PageHeaderTabsProps = Omit<React.ComponentProps<typeof Tabs>, 'orientation'> &
    Pick<React.ComponentProps<typeof TabsList>, 'activateOnFocus' | 'loopFocus'>

export const PageHeaderTabs = React.forwardRef<HTMLDivElement, PageHeaderTabsProps>(function PageHeaderTabs(
    {
        className,
        children,
        'aria-label': ariaLabel,
        'aria-labelledby': ariaLabelledBy,
        activateOnFocus,
        loopFocus,
        ...props
    },
    ref
) {
    return (
        <Tabs ref={ref} data-slot="page-header-tabs" className={cn('me-auto min-w-0', className)} {...props}>
            <TabsScroller>
                <TabsList
                    variant="line"
                    aria-label={ariaLabel}
                    aria-labelledby={ariaLabelledBy}
                    activateOnFocus={activateOnFocus}
                    loopFocus={loopFocus}
                    className="h-9.5"
                >
                    {children}
                </TabsList>
            </TabsScroller>
        </Tabs>
    )
})

const TabActionsMenuContext = React.createContext(false)

export interface PageHeaderTabActionsProps extends React.ComponentProps<'div'> {
    menuLabel?: string
}

export const PageHeaderTabActions = React.forwardRef<HTMLDivElement, PageHeaderTabActionsProps>(
    function PageHeaderTabActions({ className, children, menuLabel = 'More actions', ...props }, ref) {
        const fold = React.useContext(FoldContext)
        const menuItems = actionList(children).filter(
            (child) => React.isValidElement(child) && child.type === PageHeaderAction
        )
        return (
            <div
                ref={ref}
                data-slot="page-header-tab-actions"
                className={cn('flex shrink-0 items-center gap-1', className)}
                {...props}
            >
                {fold !== 'narrow'
                    ? children
                    : menuItems.length > 0 && (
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
                      )}
            </div>
        )
    }
)

export interface PageHeaderActionProps extends Omit<
    React.ComponentProps<typeof Button>,
    'children' | 'size' | 'variant' | 'onClick'
> {
    label: string
    icon?: React.ReactNode
    onClick?: React.MouseEventHandler<HTMLElement>
    variant?: 'default' | 'outline' | 'primary' | 'destructive'
    'data-attr'?: string
}

/**
 * A tab action that forwards its ref, so it can be a menu trigger's `render`. The narrow ⋮ menu keeps only `label`,
 * `icon`, `onClick`, `variant`, `disabledReason`, `render` and `data-attr`, and `disabled` or `loading` disables it.
 */
export const PageHeaderAction = React.forwardRef<HTMLButtonElement, PageHeaderActionProps>(function PageHeaderAction(
    {
        label,
        icon,
        onClick,
        variant = 'outline',
        disabled,
        loading,
        disabledReason,
        render,
        'data-attr': dataAttr,
        ...props
    },
    ref
) {
    const inMenu = React.useContext(TabActionsMenuContext)
    if (inMenu) {
        return (
            <DropdownMenuItem
                variant={variant === 'destructive' ? 'destructive' : 'default'}
                disabled={disabled || loading}
                disabledReason={disabledReason}
                render={render}
                onClick={onClick}
                data-attr={dataAttr}
            >
                {icon}
                {label}
            </DropdownMenuItem>
        )
    }
    return (
        <Button
            ref={ref}
            size="sm"
            variant={variant}
            disabled={disabled}
            loading={loading}
            disabledReason={disabledReason}
            render={render}
            onClick={onClick}
            data-attr={dataAttr}
            {...props}
        >
            {icon}
            {label}
        </Button>
    )
})
