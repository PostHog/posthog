import './MCPWrapped.scss'

import { useActions, useValues } from 'kea'
import { CSSProperties } from 'react'

import { LemonButton } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { mcpWrappedLogic } from './mcpWrappedLogic'
import { CARD_THEMES } from './wrappedTheme'

// The intro card's color, so the button reads as the way into the story.
const BUTTON_COLOR = { '--wrapped-color': CARD_THEMES.intro.background } as CSSProperties

function WrappedButtonContent({ quill }: { quill: boolean }): JSX.Element | null {
    const { wrapped } = useValues(mcpWrappedLogic)
    const { openStory } = useActions(mcpWrappedLogic)
    if (!wrapped) {
        return null
    }
    const Hoggie = CARD_THEMES.intro.hoggie
    const content = (
        <>
            <Hoggie className="h-5 w-5" loading="eager" />
            Your {wrapped.year} Wrapped
        </>
    )
    return quill ? (
        <Button
            variant="outline"
            className="MCPWrapped__header-button"
            style={BUTTON_COLOR}
            onClick={() => openStory('header_button')}
            data-attr="mcp-wrapped-header-button"
        >
            {content}
        </Button>
    ) : (
        <LemonButton
            type="secondary"
            size="small"
            className="MCPWrapped__header-button"
            style={BUTTON_COLOR}
            onClick={() => openStory('header_button')}
            data-attr="mcp-wrapped-header-button"
        >
            {content}
        </LemonButton>
    )
}

/** Reopens MCP Wrapped from the scene header while a wrap is fresh. Mounts nothing with the flag off. */
export function WrappedButton({ quill }: { quill: boolean }): JSX.Element | null {
    const enabled = useFeatureFlag('MCP_ANALYTICS_WRAPPED')
    return enabled ? <WrappedButtonContent quill={quill} /> : null
}
