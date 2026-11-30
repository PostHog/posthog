import './MCPWrapped.scss'

import { useActions, useValues } from 'kea'

import { colors } from '@posthog/brand/colors'
import { LemonModal } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { mcpWrappedLogic } from './mcpWrappedLogic'
import { WrappedStoryPlayer } from './WrappedStoryPlayer'
import { CARD_THEMES } from './wrappedTheme'

// The brand blue on a tint of itself, so the call count reads as the one figure that matters in both themes.
const HIGHLIGHT = {
    color: colors.blue.core,
    background: `color-mix(in srgb, ${colors.blue.core} 16%, transparent)`,
}

function WrappedTeaser(): JSX.Element | null {
    const { wrapped } = useValues(mcpWrappedLogic)
    const { openStory, closeWrapped } = useActions(mcpWrappedLogic)
    if (!wrapped) {
        return null
    }
    const Hoggie = CARD_THEMES.intro.hoggie
    return (
        <div className="MCPWrapped__teaser relative overflow-hidden rounded-xl bg-surface-primary p-8 pr-52 text-primary">
            <div className="MCPWrapped__rise flex flex-col gap-2">
                <span className="font-mono text-xs uppercase tracking-wider text-secondary">
                    MCP Wrapped · {wrapped.year}
                </span>
                <h2 className="m-0 text-2xl font-semibold leading-tight">Your MCP Wrapped is ready</h2>
                <p className="m-0 text-sm text-balance">
                    <span className="rounded px-1 font-semibold" style={HIGHLIGHT}>
                        {wrapped.cards.tool_calls.total_calls.toLocaleString('en-US')} tool calls
                    </span>
                    , your most-called tools, and the AI apps and models behind them.
                </p>
                <div className="mt-3 flex gap-2">
                    <Button
                        variant="primary"
                        size="lg"
                        className="MCPWrapped__flat-button"
                        onClick={() => openStory('pop_up')}
                        data-attr="mcp-wrapped-teaser-play"
                    >
                        Play
                    </Button>
                    <Button
                        variant="secondary"
                        size="lg"
                        className="MCPWrapped__flat-button"
                        onClick={closeWrapped}
                        data-attr="mcp-wrapped-teaser-later"
                    >
                        Later
                    </Button>
                </div>
            </div>
            {/* Sized from the card's height and run off its bottom edge, so it fills the space beside the text at any
                text length and the card crops its feet and shadow. */}
            <div className="MCPWrapped__pop absolute -bottom-[58%] -right-10 h-[155%]">
                <Hoggie className="relative h-full w-auto" loading="eager" />
            </div>
        </div>
    )
}

function MCPWrappedOverlay(): JSX.Element | null {
    const { view } = useValues(mcpWrappedLogic)
    const { closeWrapped } = useActions(mcpWrappedLogic)
    if (view === 'closed') {
        return null
    }
    return (
        <LemonModal
            isOpen
            onClose={closeWrapped}
            simple
            hideCloseButton
            width={view === 'teaser' ? 620 : 400}
            className="!border-none !bg-transparent !shadow-none"
            overlayClassName="MCPWrapped__overlay"
            data-attr="mcp-wrapped"
        >
            {view === 'teaser' ? <WrappedTeaser /> : <WrappedStoryPlayer />}
        </LemonModal>
    )
}

/** The MCP Wrapped pop-up and story. Mounts nothing while the flag is off. */
export function MCPWrapped(): JSX.Element | null {
    const enabled = useFeatureFlag('MCP_ANALYTICS_WRAPPED')
    return enabled ? <MCPWrappedOverlay /> : null
}
