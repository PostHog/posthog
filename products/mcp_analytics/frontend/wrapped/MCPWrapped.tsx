import './MCPWrapped.scss'

import { useActions, useValues } from 'kea'

import { LemonModal } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { mcpWrappedLogic } from './mcpWrappedLogic'
import { WrappedStoryPlayer } from './WrappedStoryPlayer'
import { CARD_THEMES } from './wrappedTheme'

function WrappedTeaser(): JSX.Element | null {
    const { wrapped } = useValues(mcpWrappedLogic)
    const { openStory, closeWrapped } = useActions(mcpWrappedLogic)
    if (!wrapped) {
        return null
    }
    const Hoggie = CARD_THEMES.intro.hoggie
    return (
        <div className="MCPWrapped__teaser relative overflow-hidden rounded-xl bg-surface-primary p-8 pr-64 text-primary">
            <div className="MCPWrapped__rise flex flex-col gap-2">
                <span className="font-mono text-xs uppercase tracking-wider text-secondary">MCP recap</span>
                <h2 className="m-0 text-2xl font-semibold leading-tight">Your MCP recap is ready</h2>
                <p className="m-0 text-sm">
                    <span className="MCPWrapped__highlight rounded px-1 font-semibold">
                        {wrapped.cards.tool_calls.total_calls.toLocaleString('en-US')} tool calls
                    </span>
                    , <span className="whitespace-nowrap">your most-called tools,</span>
                    <span className="block">and the AI apps and models behind them.</span>
                    <span className="block">It takes about a minute.</span>
                </p>
                <div className="mt-4 flex gap-3.5">
                    <Button
                        variant="primary"
                        className="MCPWrapped__button"
                        onClick={() => openStory('pop_up')}
                        data-attr="mcp-wrapped-teaser-play"
                    >
                        Play
                    </Button>
                    <Button
                        variant="secondary"
                        className="MCPWrapped__button MCPWrapped__teaser-later"
                        onClick={closeWrapped}
                        data-attr="mcp-wrapped-teaser-later"
                    >
                        Later
                    </Button>
                </div>
            </div>
            {/* A fixed size, run off the card's bottom edge so the card crops its feet and shadow. A size taken from
                the card's height would grow with a long call count and cover the text that the right padding keeps
                clear of it. */}
            <div className="MCPWrapped__pop absolute -bottom-32 -right-10 h-86">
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

/** The MCP analytics recap pop-up and story. Mounts nothing while the flag is off. */
export function MCPWrapped(): JSX.Element | null {
    const enabled = useFeatureFlag('MCP_ANALYTICS_WRAPPED')
    return enabled ? <MCPWrappedOverlay /> : null
}
