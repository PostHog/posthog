import { ContentAutopilotRateBar } from './ContentAutopilotRateBar'

/** A named share as a bar, for the summary above a table. The base goes in the tooltip, never the label. */
export const ContentAutopilotLabelledRateBar = ({
    label,
    rate,
    tooltip,
}: {
    label: string
    rate: number | null
    tooltip?: string
}): JSX.Element => (
    <div className="flex items-center gap-3">
        <span className="w-36 shrink-0 text-xs text-muted-foreground">{label}</span>
        <div className="w-48 max-w-full">
            <ContentAutopilotRateBar rate={rate} tooltip={tooltip} />
        </div>
    </div>
)
