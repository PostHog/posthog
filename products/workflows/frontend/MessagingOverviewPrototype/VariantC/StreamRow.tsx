// PROTOTYPE (throwaway): one row of the activity stream.
import { TZLabel } from 'lib/components/TZLabel'
import { dayjs } from 'lib/dayjs'

import { SentEmail } from '../prototypeData'
import { EmailStatusTag } from '../shared/EmailStatusTag'
import { SourceTag } from '../shared/SourceTag'

export function StreamRow({
    email,
    selected,
    onSelect,
    ghost = false,
}: {
    email: SentEmail
    selected: boolean
    onSelect?: () => void
    ghost?: boolean
}): JSX.Element {
    return (
        <button
            type="button"
            onClick={onSelect}
            disabled={ghost}
            className={`flex w-full cursor-pointer items-center gap-3 border-b px-3 py-2 text-left last:border-b-0 ${
                selected ? 'bg-accent-highlight-secondary' : 'hover:bg-surface-secondary'
            } ${ghost ? 'cursor-default opacity-40' : ''}`}
        >
            <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                    <span className="truncate text-sm font-semibold">{email.recipient}</span>
                    <EmailStatusTag status={email.status} />
                </div>
                <div className="truncate text-xs text-secondary">{email.subject}</div>
            </div>
            <div className="hidden shrink-0 flex-col items-end gap-0.5 @min-[40rem]/main-content:flex">
                <SourceTag source={email.source} />
                <span className="max-w-40 truncate text-[11px] text-tertiary">{email.sourceName}</span>
            </div>
            <div className="w-20 shrink-0 text-right text-xs text-secondary">
                {ghost ? <span>example</span> : <TZLabel time={dayjs().subtract(email.minutesAgo, 'minute')} />}
            </div>
        </button>
    )
}
