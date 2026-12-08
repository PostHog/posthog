import { cn } from 'lib/utils/css-classes'

import type { MCPWrappedCardsApi } from '../../generated/api.schemas'
import { ARCHETYPE_NAMES, ARCHETYPE_TAGLINES, shareTiles } from '../storyCards'
import { WrappedCard } from '../WrappedCard'
import { shareTheme } from '../wrappedTheme'
import { SharePlug } from './SharePlug'
import { ShareStat } from './ShareStat'

/** The poster at the end of the story. The download uses its square version, `ShareSquare`. */
export function ShareCard({
    cards,
    projectName,
    year,
}: {
    cards: MCPWrappedCardsApi
    projectName: string
    year: number
}): JSX.Element {
    const { archetype } = cards.archetype
    const theme = shareTheme(archetype)
    const Hoggie = theme.hoggie
    const tiles = shareTiles(cards)
    return (
        <WrappedCard cardKey="share" kicker="MCP analytics recap · by PostHog" theme={theme} hideHoggie>
            <h2 className="MCPWrapped__rise m-0 text-2xl font-semibold leading-tight [overflow-wrap:anywhere]">
                {projectName} MCP server in{' '}
                {year}
            </h2>
            {/* The hedgehog takes the space the title and stats leave, so a long project or tool name shrinks
                    it rather than pushing the stats off the poster. */}
            <div className="MCPWrapped__pop flex min-h-0 flex-1 flex-col items-center gap-1 text-center">
                <div className="relative flex min-h-0 flex-1 items-end justify-center">
                    <Hoggie className="MCPWrapped__hero-hoggie relative h-full max-h-40 w-auto" loading="eager" />
                </div>
                <p className="m-0 text-3xl font-semibold leading-tight">{ARCHETYPE_NAMES[archetype]}</p>
                <p className="m-0 text-sm">{ARCHETYPE_TAGLINES[archetype]}</p>
            </div>
            <dl className="MCPWrapped__rise m-0 grid grid-cols-2 gap-x-5">
                {tiles.map((tile, index) => (
                    <ShareStat
                        key={tile.label}
                        tile={tile}
                        className={cn(
                            'border-t border-white/10 py-2.5',
                            // An odd stat out spans the row, so the list stays balanced when data is missing.
                            tiles.length % 2 === 1 && index === tiles.length - 1 && 'col-span-2'
                        )}
                    />
                ))}
            </dl>
            <SharePlug />
        </WrappedCard>
    )
}
