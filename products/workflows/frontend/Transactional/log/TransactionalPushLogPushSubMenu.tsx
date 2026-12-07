import {
    DropdownMenuRadioGroup,
    DropdownMenuRadioItem,
    DropdownMenuSub,
    DropdownMenuSubContent,
    DropdownMenuSubTrigger,
    FilterOption,
} from '@posthog/quill'

const ALL = 'all'

/** Like quill's FilterRadioSubMenu, but its menu is portaled with the log's replay and capture exclusions, since the
 * options are push notification names. */
export function TransactionalPushLogPushSubMenu({
    options,
    workflowId,
    onChange,
}: {
    options: readonly FilterOption[]
    workflowId: string | null
    onChange: (workflowId: string | null) => void
}): JSX.Element {
    const selected = options.find((option) => option.value === workflowId)?.label ?? 'All push notifications'
    return (
        <DropdownMenuSub>
            <DropdownMenuSubTrigger data-attr="transactional-push-log-push-filter">
                <span>Push notification</span>
                <span
                    title={selected}
                    className={`flex-1 truncate pl-4 text-right ph-no-capture ${
                        workflowId ? 'text-primary' : 'text-muted-foreground'
                    }`}
                >
                    {selected}
                </span>
            </DropdownMenuSubTrigger>
            <DropdownMenuSubContent className="ph-replay-block ph-no-capture">
                <DropdownMenuRadioGroup
                    value={workflowId ?? ALL}
                    onValueChange={(next) => onChange(next === ALL ? null : (next as string))}
                >
                    <DropdownMenuRadioItem value={ALL}>All push notifications</DropdownMenuRadioItem>
                    {options.map((option) => (
                        <DropdownMenuRadioItem key={option.value} value={option.value}>
                            {option.label}
                        </DropdownMenuRadioItem>
                    ))}
                </DropdownMenuRadioGroup>
            </DropdownMenuSubContent>
        </DropdownMenuSub>
    )
}
