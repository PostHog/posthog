import { Button, type ButtonProps, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { useFloatingContainer } from 'lib/hooks/useFloatingContainerContext'

export function QuillPlayerBarButton({
    size = 'icon-sm',
    tooltip,
    closeTooltipOnClick = true,
    children,
    ...props
}: ButtonProps & { closeTooltipOnClick?: boolean }): JSX.Element {
    const floatingContainer = useFloatingContainer()

    return (
        <span data-quill className="flex items-center text-foreground">
            <Tooltip>
                <TooltipTrigger delay={0} closeOnClick={closeTooltipOnClick} render={<Button size={size} {...props} />}>
                    {children}
                </TooltipTrigger>
                <TooltipContent container={floatingContainer ?? undefined}>{tooltip}</TooltipContent>
            </Tooltip>
        </span>
    )
}
