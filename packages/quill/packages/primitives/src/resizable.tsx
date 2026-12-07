import './resizable.css'

import * as React from 'react'
import * as ResizablePrimitive from 'react-resizable-panels'

import { cn } from './lib/utils'

function ResizablePanelGroup({ className, ...props }: ResizablePrimitive.GroupProps): React.ReactElement {
    return (
        <ResizablePrimitive.Group
            // The library swaps in directional resize cursors mid-drag; resizable.css draws ours instead.
            disableCursor
            data-quill
            data-slot="resizable-panel-group"
            className={cn(
                'group/resizable-panel-group flex h-full w-full aria-[orientation=vertical]:flex-col',
                className
            )}
            {...props}
        />
    )
}

function ResizablePanel({ ...props }: ResizablePrimitive.PanelProps): React.ReactElement {
    return <ResizablePrimitive.Panel data-slot="resizable-panel" {...props} />
}

const ResizableHandle = React.forwardRef<
    HTMLDivElement,
    Omit<ResizablePrimitive.SeparatorProps, 'elementRef'> & {
        withHandle?: boolean
    }
>(function ResizableHandle({ withHandle, className, ...props }, forwardedRef) {
    const elementRef = React.useRef<HTMLDivElement | null>(null)
    const setElementRef = React.useCallback(
        (element: HTMLDivElement | null) => {
            elementRef.current = element
            if (typeof forwardedRef === 'function') {
                forwardedRef(element)
            } else if (forwardedRef) {
                forwardedRef.current = element
            }
        },
        [forwardedRef]
    )

    React.useEffect(() => {
        const el = elementRef.current
        if (!el) {
            return
        }
        const handlePointerUp = (): void => {
            el.blur()
        }
        el.addEventListener('pointerup', handlePointerUp)
        return () => el.removeEventListener('pointerup', handlePointerUp)
    }, [])

    return (
        <ResizablePrimitive.Separator
            data-quill
            data-slot="resizable-handle"
            elementRef={setElementRef}
            className={cn('quill-resizable__handle flex items-center justify-center', className)}
            {...props}
        >
            {withHandle && <div />}
        </ResizablePrimitive.Separator>
    )
})

/**
 * The look of `ResizableHandle` (a line with a pill) without a panel group, for an edge that resizes something
 * else, such as a popup. The caller handles the drag. A `render` target, so it can sit inside a `TooltipTrigger`.
 */
const ResizeGrip = React.forwardRef<
    HTMLDivElement,
    React.ComponentProps<'div'> & {
        orientation?: 'vertical' | 'horizontal'
        withHandle?: boolean
        /** `sm` is a shorter, thinner handle for a tight edge, such as a table header. */
        size?: 'default' | 'sm'
    }
>(function ResizeGrip({ orientation = 'vertical', withHandle = true, size = 'default', className, ...props }, ref) {
    return (
        <div
            ref={ref}
            role="separator"
            aria-orientation={orientation}
            data-quill
            data-slot="resize-grip"
            data-size={size}
            className={cn(
                'quill-resizable__handle flex items-center justify-center',
                orientation === 'vertical' ? 'cursor-col-resize' : 'cursor-row-resize',
                className
            )}
            {...props}
        >
            {withHandle && <div />}
        </div>
    )
})

export { ResizableHandle, ResizablePanel, ResizablePanelGroup, ResizeGrip }
