import type { MCPWrappedIntroCardApi } from '../../generated/api.schemas'
import { formatMonth } from '../storyCards'
import { WrappedCard } from '../WrappedCard'
import { CARD_THEMES } from '../wrappedTheme'

/** The cover of the story: whose server it is, the year in big type, and the hedgehog that opens it. */
export function IntroCard({
    card,
    projectName,
    year,
}: {
    card: MCPWrappedIntroCardApi
    projectName: string
    year: number
}): JSX.Element {
    const Hoggie = CARD_THEMES.intro.hoggie
    return (
        <WrappedCard cardKey="intro" kicker={`MCP analytics recap ${year}`} hideHoggie>
            <div className="MCPWrapped__rise">
                <div className="text-2xl font-semibold leading-tight">{projectName} MCP server in</div>
                <h2 className="m-0 text-8xl font-semibold leading-none tracking-tight tabular-nums">{year}</h2>
            </div>
            <p className="MCPWrapped__rise m-0 text-base">
                Tracked with MCP analytics since{' '}
                <span className="MCPWrapped__mark">{formatMonth(card.tracked_since)}</span>. Here's how AI agents used
                it.
            </p>
            {/* The hedgehog takes the rest of the card and its bottom padding, so the cover never has an empty half. */}
            <div className="MCPWrapped__pop relative -mb-6 flex min-h-0 flex-1 items-end justify-center">
                <Hoggie
                    className="MCPWrapped__hero-hoggie relative h-full w-auto origin-bottom scale-105"
                    loading="eager"
                />
            </div>
        </WrappedCard>
    )
}
