import { IconChevronDown, IconChevronLeft, IconExpand45, IconX } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { KeyboardShortcut } from 'lib/lemon-ui/KeyboardShortcut/KeyboardShortcut'

import type { TraceDrawerPosition } from '../traceDrawerLogic'

export interface TraceDrawerToolbarProps {
    showNavigation?: boolean
    /** Null when the open trace is not in the list. */
    position: TraceDrawerPosition | null
    /** Why the open trace is in the list, when the list says. */
    label?: string | null
    onPrevious: (() => void) | null
    onNext: (() => void) | null
    fullPageHref: string
    fullPageInNewTab?: boolean
    onClose: () => void
    /** For a trace opened from an entity drawer: returns to that drawer. */
    back?: { label: string; onBack: () => void }
}

const NOT_IN_LIST_REASON = "This trace isn't in the list"

export function TraceDrawerToolbar({
    showNavigation = true,
    position,
    label,
    onPrevious,
    onNext,
    fullPageHref,
    fullPageInNewTab = false,
    onClose,
    back,
}: TraceDrawerToolbarProps): JSX.Element {
    return (
        // Below the lg breakpoint the app's navigation button floats over the top left corner of the page, where a
        // full-width drawer starts its toolbar, so the padding keeps the first button clear of it.
        <div className="flex min-w-0 flex-1 items-center gap-1 max-lg:pl-7">
            {back && (
                <LemonButton
                    size="small"
                    type="tertiary"
                    icon={<IconChevronLeft />}
                    onClick={back.onBack}
                    data-attr="trace-drawer-back"
                    truncate
                    className="min-w-0 max-w-60"
                    tooltip={<span className="ph-sensitive ph-mask select-none">{back.label}</span>}
                >
                    {/* The label can be customer text, such as an error message or a person's email. ph-sensitive
                    keeps the click in autocapture without its text, ph-mask masks the text in session replay, and
                    select-none keeps it out of copied-text capture, which ph-sensitive does not cover. */}
                    <span className="ph-sensitive ph-mask select-none">{back.label}</span>
                </LemonButton>
            )}
            {showNavigation && (
                <>
                    <LemonButton
                        size="small"
                        icon={<IconChevronDown className="rotate-180" />}
                        tooltip={
                            <>
                                Previous trace <KeyboardShortcut p />
                            </>
                        }
                        aria-label="Previous trace"
                        data-attr="trace-drawer-previous"
                        onClick={onPrevious ?? undefined}
                        disabledReason={
                            onPrevious ? undefined : position ? 'This is the first trace' : NOT_IN_LIST_REASON
                        }
                    />
                    <LemonButton
                        size="small"
                        icon={<IconChevronDown />}
                        tooltip={
                            <>
                                Next trace <KeyboardShortcut n />
                            </>
                        }
                        aria-label="Next trace"
                        data-attr="trace-drawer-next"
                        onClick={onNext ?? undefined}
                        disabledReason={
                            onNext ? undefined : position ? 'This is the last loaded trace' : NOT_IN_LIST_REASON
                        }
                    />
                    {position && position.total !== null ? (
                        <span className="ml-1 whitespace-nowrap text-xs text-secondary" aria-live="polite">
                            {`${position.index + 1} of ${position.total}`}
                        </span>
                    ) : null}
                    {label ? (
                        <span
                            // The label can carry raw event text, such as an evaluator's reasoning.
                            className="ph-no-capture ml-2 min-w-0 truncate text-xs"
                            title={label}
                            data-attr="trace-drawer-row-label"
                        >
                            {label}
                        </span>
                    ) : null}
                </>
            )}
            <div className="ml-auto flex shrink-0 items-center gap-1">
                <LemonButton
                    size="small"
                    type="secondary"
                    icon={<IconExpand45 />}
                    to={fullPageHref}
                    targetBlank={fullPageInNewTab}
                    // The link carries the list's params, such as an error message it is scoped to. Replay
                    // compresses its snapshots before any redaction runs, so the link stays out of recordings.
                    className="ph-no-capture"
                    data-attr="trace-drawer-full-page"
                >
                    Open full page
                </LemonButton>
                <LemonButton
                    size="small"
                    icon={<IconX />}
                    tooltip={
                        <>
                            Close <KeyboardShortcut escape />
                        </>
                    }
                    aria-label="Close"
                    data-attr="trace-drawer-close"
                    onClick={onClose}
                />
            </div>
        </div>
    )
}
