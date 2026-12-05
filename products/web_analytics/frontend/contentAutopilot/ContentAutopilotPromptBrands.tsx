import { Text, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import type { AEOPromptBrandMentionApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { ContentAutopilotFavicon } from './ContentAutopilotFavicon'
import { formatShare } from './shares'

const MAX_LOGOS = 5

/** The favicons of the tracked brands a prompt's answers named, each brand once, most named first.
 *  The tooltip names each brand with the share of answers that named it. */
export const ContentAutopilotPromptBrands = ({ brands }: { brands: AEOPromptBrandMentionApi[] }): JSX.Element => {
    if (brands.length === 0) {
        return (
            <Text size="xs" variant="muted" render={<span />}>
                -
            </Text>
        )
    }
    const hidden = brands.length - MAX_LOGOS
    return (
        <Tooltip>
            <TooltipTrigger
                render={
                    <span
                        className="flex items-center gap-1"
                        tabIndex={0}
                        aria-label={brands.map((brand) => brand.name).join(', ')}
                        data-attr="content-autopilot-prompt-brands"
                    />
                }
            >
                {brands.slice(0, MAX_LOGOS).map((brand) => (
                    <ContentAutopilotFavicon key={brand.domain} domain={brand.domain} />
                ))}
                {hidden > 0 ? (
                    <Text size="xs" variant="muted" render={<span className="tabular-nums" />}>
                        +{hidden}
                    </Text>
                ) : null}
            </TooltipTrigger>
            <TooltipContent>
                <div className="flex flex-col gap-1">
                    {brands.map((brand) => (
                        <div key={brand.domain} className="flex items-center gap-2">
                            <ContentAutopilotFavicon domain={brand.domain} />
                            <span className="min-w-0 flex-1 truncate">
                                {brand.name}
                                {brand.is_own ? ' (you)' : ''}
                            </span>
                            <span className="tabular-nums">{formatShare(brand.share)}</span>
                        </div>
                    ))}
                </div>
            </TooltipContent>
        </Tooltip>
    )
}
