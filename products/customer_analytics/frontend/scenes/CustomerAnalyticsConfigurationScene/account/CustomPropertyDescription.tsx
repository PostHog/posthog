import { Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

export function CustomPropertyDescription({ description }: { description: string }): JSX.Element {
    return (
        <Popover>
            <PopoverTrigger openOnHover className="ph-no-capture line-clamp-2 wrap-anywhere text-left">
                {description}
            </PopoverTrigger>
            <PopoverContent aria-label="Full description" align="start" arrow className="ph-no-capture">
                <div
                    role="region"
                    aria-label="Description"
                    tabIndex={0}
                    className="max-h-64 overflow-y-auto whitespace-pre-wrap wrap-anywhere"
                >
                    {description}
                </div>
            </PopoverContent>
        </Popover>
    )
}
