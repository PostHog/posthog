import { useActions, useValues } from 'kea'
import { useRef, useState } from 'react'

import { IconDownload } from '@posthog/icons'
import { lemonToast } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { downloadBlob } from 'lib/components/ExportButton/exporter'
import { teamLogic } from 'scenes/teamLogic'

import { ShareSquare } from './cards/ShareSquare'
import { mcpWrappedLogic } from './mcpWrappedLogic'
import { captureShareCard } from './shareImage'

/** Downloads the poster as a square image. It sits under the poster, so it is never part of the picture. */
export function ShareActions(): JSX.Element | null {
    const { wrapped } = useValues(mcpWrappedLogic)
    const { currentTeam } = useValues(teamLogic)
    const { shareCaptured } = useActions(mcpWrappedLogic)
    const [busy, setBusy] = useState(false)
    const squareRef = useRef<HTMLDivElement>(null)

    if (!wrapped) {
        return null
    }

    const download = async (): Promise<void> => {
        if (!squareRef.current) {
            return
        }
        setBusy(true)
        try {
            downloadBlob(await captureShareCard(squareRef.current), `mcp-analytics-recap-${wrapped.year}.png`)
            shareCaptured('download')
        } catch {
            lemonToast.error('Couldn’t create the image. Try again.')
        } finally {
            setBusy(false)
        }
    }

    return (
        <div className="mt-3 flex justify-center">
            {/* The square is laid out off screen: the capture needs it rendered, and people only see the story.
                `inert` keeps its footer link out of the tab order. React 18 types lack the attribute. */}
            <div className="fixed left-[-10000px] top-0" aria-hidden {...{ inert: '' }}>
                <ShareSquare
                    ref={squareRef}
                    cards={wrapped.cards}
                    projectName={currentTeam?.name ?? 'Your project'}
                    year={wrapped.year}
                />
            </div>
            <Button
                variant="primary"
                className="MCPWrapped__button"
                onClick={() => void download()}
                loading={busy}
                data-attr="mcp-wrapped-share-download"
            >
                <IconDownload />
                Download
            </Button>
        </div>
    )
}
