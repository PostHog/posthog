import { IconSparkles } from '@posthog/icons'

export function WorkflowTemplateAiBadge(): JSX.Element {
    return (
        <span className="flex items-center gap-1 shrink-0 px-1.5 py-0.5 rounded text-xs font-semibold text-ai bg-ai/10">
            <IconSparkles />
            AI
        </span>
    )
}
