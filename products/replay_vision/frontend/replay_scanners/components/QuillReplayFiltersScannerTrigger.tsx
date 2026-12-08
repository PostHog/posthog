import { IconSparkles } from '@posthog/icons'
import { Badge, Button } from '@posthog/quill'

import type { ScannerHandoffFromFilters } from '../scannerHandoffFromFilters'

/** The "Have AI watch" button, shared by the placeholder and the real entry point so they look the same. */
export function QuillReplayFiltersScannerTrigger({
    handoff,
    onClick,
}: {
    handoff: ScannerHandoffFromFilters
    onClick: () => void
}): JSX.Element {
    return (
        <Button
            variant="outline"
            onClick={onClick}
            // Frozen: autocapture and the filters story find the entry point by it.
            data-attr="replay-save-filters-as-scanner"
        >
            <IconSparkles className="text-ai" />
            {handoff.narrowsSessions ? 'Have AI watch recordings like these' : 'Have AI watch new recordings'}
            <Badge variant="info">New</Badge>
        </Button>
    )
}
