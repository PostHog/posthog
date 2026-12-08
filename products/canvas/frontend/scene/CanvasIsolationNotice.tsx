import { useValues } from 'kea'

import { canvasIsolationLogic } from './canvasIsolationLogic'
import { CanvasStatusIssue } from './CanvasStatusIssue'

export function CanvasIsolationNotice({ canvasId }: { canvasId: string }): JSX.Element | null {
    const { isolated } = useValues(canvasIsolationLogic({ canvasId }))
    if (!isolated) {
        return null
    }
    return (
        <div className="flex items-center" data-attr="canvas-isolation-notice">
            <CanvasStatusIssue
                label="Limited"
                badgeVariant="warning"
                title="Some canvas features are off for you"
                description="Your data access differs from that of the people who wrote this canvas, so it can't share data with others for you. Shared boards, captured events, actions and agent requests won't work. It still shows your own data."
                details={[]}
                dataAttr="canvas-isolation-details"
            />
        </div>
    )
}
