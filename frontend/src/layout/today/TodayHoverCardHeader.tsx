import { ReactNode } from 'react'

import { Item, ItemActions, ItemContent, ItemTitle, cn } from '@posthog/quill'

// The body lines up with the title, so its indent is the icon's width plus the gap after it.
const ICON_SIZES = {
    sm: { icon: 'h-lh w-4 [&>svg]:size-4', title: 'items-start', indent: 'pl-6' },
    // The stacked object icon is taller than a line, so the title centers on it.
    lg: { icon: 'w-[22px]', title: 'items-center', indent: 'pl-7.5' },
} as const

export function TodayHoverCardHeader({
    icon,
    iconSize = 'sm',
    title,
    badge,
    description,
    actions,
    className,
    children,
}: {
    icon?: ReactNode
    iconSize?: keyof typeof ICON_SIZES
    title: ReactNode
    badge?: ReactNode
    description?: ReactNode
    actions?: ReactNode
    className?: string
    children?: ReactNode
}): JSX.Element {
    const sizes = ICON_SIZES[iconSize]
    const indent = icon ? sizes.indent : undefined
    return (
        <Item size="xs" className={cn('flex-nowrap items-start', className)}>
            <ItemContent className="min-w-0 gap-2">
                {/* `wrap-anywhere`: the title sizes to its content, so a long URL in it would widen the card. */}
                <ItemTitle className={cn('flex gap-2 wrap-anywhere', sizes.title)}>
                    {icon && (
                        <span className={cn('flex shrink-0 items-center justify-center', sizes.icon)}>{icon}</span>
                    )}
                    <span className="min-w-0 flex-1 font-semibold">{title}</span>
                    {badge}
                </ItemTitle>
                {description && <p className={cn('m-0 text-xs', indent)}>{description}</p>}
                {children && <div className={cn('flex flex-col gap-1.5', indent)}>{children}</div>}
            </ItemContent>
            {actions && <ItemActions className="self-start">{actions}</ItemActions>}
        </Item>
    )
}
