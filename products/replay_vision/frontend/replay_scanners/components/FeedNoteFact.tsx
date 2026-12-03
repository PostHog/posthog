import { cn } from 'lib/utils/css-classes'

import { FeedNoteBox } from './FeedNoteBox'
import { type StatusTone, TONE_DOT } from './ScannerStatusLabel'

export function FeedNoteFact({ tone, children }: { tone: StatusTone; children: React.ReactNode }): JSX.Element {
    return (
        <FeedNoteBox>
            <span className={cn('size-2 shrink-0 rounded-full', TONE_DOT[tone])} aria-hidden />
            <span className="text-sm">{children}</span>
        </FeedNoteBox>
    )
}
