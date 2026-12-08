import { IconX } from '@posthog/icons'
import { Button, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

export function TodayPlaceRemoveButton({ label, onClick }: { label: string; onClick: () => void }): JSX.Element {
    return (
        <Tooltip disableHoverablePopup>
            <TooltipTrigger
                render={
                    <Button size="icon-xs" aria-label={`Remove ${label}`} onClick={onClick}>
                        <IconX />
                    </Button>
                }
            />
            <TooltipContent className="pointer-events-none">{`Remove ${label}`}</TooltipContent>
        </Tooltip>
    )
}
