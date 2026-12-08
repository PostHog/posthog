import { forwardRef } from 'react'

import type { MCPWrappedCardsApi } from '../../generated/api.schemas'
import { ARCHETYPE_NAMES, ARCHETYPE_TAGLINES, shareTiles } from '../storyCards'
import { shareTheme } from '../wrappedTheme'
import { SharePlug } from './SharePlug'
import { ShareStat } from './ShareStat'

/**
 * The poster as a square picture for LinkedIn and X. The download captures this, not the story's tall poster.
 * The stats run across the full width, so long names wrap within their cell, and the hedgehog takes whatever
 * height is left, so nothing runs off the bottom.
 */
export const ShareSquare = forwardRef<HTMLDivElement, { cards: MCPWrappedCardsApi; projectName: string; year: number }>(
    function ShareSquare({ cards, projectName, year }, ref): JSX.Element {
        const { archetype } = cards.archetype
        const theme = shareTheme(archetype)
        const Hoggie = theme.hoggie
        return (
            <div
                ref={ref}
                className="MCPWrapped__square"
                style={{ background: theme.background }}
                data-attr="mcp-wrapped-share-square"
            >
                <span className="font-mono text-xs uppercase tracking-wider opacity-80">
                    MCP analytics recap · by PostHog
                </span>
                <h2 className="m-0 line-clamp-2 text-2xl font-semibold leading-tight [overflow-wrap:anywhere]">
                    {projectName} MCP server in&nbsp;{year}
                </h2>
                <div className="flex min-h-0 flex-1 items-center justify-center gap-5">
                    <Hoggie className="h-full max-h-44 w-auto min-w-0" loading="eager" />
                    <div className="min-w-0 max-w-[55%]">
                        <p className="m-0 text-3xl font-semibold leading-tight">{ARCHETYPE_NAMES[archetype]}</p>
                        <p className="m-0 text-sm">{ARCHETYPE_TAGLINES[archetype]}</p>
                    </div>
                </div>
                <dl className="m-0 grid grid-cols-3 gap-x-4">
                    {shareTiles(cards).map((tile) => (
                        <ShareStat key={tile.label} tile={tile} className="border-t border-white/10 py-2" />
                    ))}
                </dl>
                <SharePlug />
            </div>
        )
    }
)
