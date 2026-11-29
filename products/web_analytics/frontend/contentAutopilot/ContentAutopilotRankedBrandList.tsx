import { AiVisibilityTag } from './AiVisibilityTag'
import { ContentAutopilotSiteLabel } from './ContentAutopilotSiteLabel'

export interface RankedBrandListItem {
    key: string
    name: string
    /** Null for your own brand, which shows a "You" tag instead of a competitor's site. */
    domain: string | null
    detail: React.ReactNode
}

/** Brands numbered in the order given, your brand marked, with a detail such as a count on the right. */
export const ContentAutopilotRankedBrandList = ({ items }: { items: RankedBrandListItem[] }): JSX.Element => (
    <ol className="m-0 p-0 list-none flex flex-col gap-1.5 text-xs">
        {items.map(({ key, name, domain, detail }, index) => (
            <li key={key} className="flex flex-wrap items-center justify-between gap-2">
                <span className="flex min-w-0 items-center gap-2">
                    <span className="w-4 shrink-0 text-right text-xs text-muted-foreground tabular-nums">
                        {index + 1}
                    </span>
                    {domain ? (
                        <ContentAutopilotSiteLabel domain={domain} isTarget={false} isCompetitor>
                            {name}
                        </ContentAutopilotSiteLabel>
                    ) : (
                        <span className="flex items-center gap-1.5">
                            <span className="font-semibold">{name}</span>
                            <AiVisibilityTag type="success">You</AiVisibilityTag>
                        </span>
                    )}
                </span>
                <span className="flex items-center gap-2 text-xs text-muted-foreground whitespace-nowrap">
                    {detail}
                </span>
            </li>
        ))}
    </ol>
)
