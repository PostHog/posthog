import { forwardRef } from 'react'

import { cn } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { SEVERITY_DOT_CLASS, SEVERITY_INDICATOR, TodayRailSeverity } from './todayRailSeverity'
import { TODAY_RAIL_SHORT_ICON_CLASS, TODAY_RAIL_SHORT_TILE_CLASS } from './todayRailShort'

export interface TodayRailTileProps extends Omit<React.HTMLAttributes<HTMLElement>, 'onClick'> {
    label: string
    icon: JSX.Element
    active: boolean
    /** Without a destination the tile renders a button, so it can trigger a menu. */
    to?: string
    onClick?: (event: React.MouseEvent<HTMLElement>) => void
    dataAttr: string
    severity?: TodayRailSeverity
    iconOnly?: boolean
}

export const TodayRailTile = forwardRef<HTMLElement, TodayRailTileProps>(function TodayRailTile(
    { label, icon, active, to, onClick, dataAttr, severity = 'none', iconOnly = false, ...props },
    ref
): JSX.Element {
    const indicator = SEVERITY_INDICATOR[severity]
    return (
        <LinkPrimitive
            ref={ref}
            aria-label={label}
            {...props}
            to={to}
            aria-current={to && active ? 'page' : undefined}
            data-attr={dataAttr}
            data-today-rail-hover
            onClick={
                to
                    ? (event) => {
                          // Cmd/ctrl and middle clicks never reach here, so the browser still opens those in a new tab.
                          event.preventDefault()
                          onClick?.(event)
                      }
                    : onClick
            }
            className={cn(
                'group flex w-full shrink-0 cursor-pointer flex-col items-center gap-1 outline-none hover:text-foreground',
                TODAY_RAIL_SHORT_TILE_CLASS,
                active ? 'text-foreground' : 'text-muted-foreground'
            )}
        >
            <span
                data-today-rail-active={active || undefined}
                className={cn(
                    'relative flex items-center justify-center rounded-md',
                    iconOnly ? 'size-8 [&_svg]:size-4' : cn('size-10 [&_svg]:size-5', TODAY_RAIL_SHORT_ICON_CLASS),
                    'group-focus-visible:ring-2 group-focus-visible:ring-[var(--ring)]',
                    active ? 'bg-[var(--fill-selected)]' : 'group-hover:bg-[var(--fill-hover)]'
                )}
            >
                {icon}
                {indicator && (
                    <span
                        aria-hidden
                        className={cn(
                            'absolute -top-0.5 -end-0.5 size-2 rounded-full ring-2 ring-[var(--chrome)]',
                            SEVERITY_DOT_CLASS[indicator]
                        )}
                    />
                )}
            </span>
            {!iconOnly && <span className="max-w-full truncate px-0.5 text-[10px] leading-3 font-medium">{label}</span>}
        </LinkPrimitive>
    )
})
