// @ts-nocheck

const ClickableDiv = (
    // ruleid: ui-click-handler-needs-a-button
    <div className="cursor-pointer" onClick={() => setExpanded(true)}>
        Show more
    </div>
)

// ruleid: ui-click-handler-needs-a-button
const ClickableSpan = <span onClick={increaseCounter}>+</span>

// ok: ui-click-handler-needs-a-button
const StopsPropagation = <div onClick={(e) => e.stopPropagation()}>{children}</div>

// ok: ui-click-handler-needs-a-button
const StopsPropagationBlock = (
    <div
        onClick={(e) => {
            e.stopPropagation()
        }}
    >
        {children}
    </div>
)

// ok: ui-click-handler-needs-a-button
const HandlesKeys = (
    <div role="button" tabIndex={0} onClick={open} onKeyDown={onKeyDown}>
        Open
    </div>
)

const KeysWithoutRole = (
    // ruleid: ui-click-handler-needs-a-button
    <div onClick={open} onKeyDown={closeOnEscape}>
        Open
    </div>
)

// ok: ui-click-handler-needs-a-button
const Button = <LemonButton onClick={() => setExpanded(true)}>Show more</LemonButton>

const Suppressed = (
    <svg>
        {/* ok: ui-click-handler-needs-a-button */}
        {/* nosemgrep: ui-click-handler-needs-a-button -- canvas hit area; the toolbar handles the keyboard */}
        <div className="hit-area" onClick={select} />
    </svg>
)
