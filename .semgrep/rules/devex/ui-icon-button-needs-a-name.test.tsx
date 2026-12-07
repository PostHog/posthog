// @ts-nocheck

// ruleid: ui-icon-button-needs-a-name
const Unnamed = <LemonButton icon={<IconTrash />} onClick={remove} />

// ruleid: ui-icon-button-needs-a-name
const UnnamedQuill = <Button size="icon-sm" variant="outline" onClick={remove} />

// ok: ui-icon-button-needs-a-name
const WithTooltip = <LemonButton icon={<IconTrash />} tooltip="Delete" onClick={remove} />

// ok: ui-icon-button-needs-a-name
const WithLabel = <LemonButton icon={<IconTrash />} aria-label="Delete" onClick={remove} />

// ok: ui-icon-button-needs-a-name
const WithText = (
    <LemonButton icon={<IconTrash />} onClick={remove}>
        Delete
    </LemonButton>
)

// ok: ui-icon-button-needs-a-name
const QuillNamed = <Button size="icon" aria-label="Close" onClick={close} />

// ok: ui-icon-button-needs-a-name
const QuillText = <Button size="sm">Save</Button>

// ok: ui-icon-button-needs-a-name
const Spread = <LemonButton icon={<IconTrash />} {...props} />

const QuillIconChild = (
    // ruleid: ui-icon-button-needs-a-name
    <Button size="icon-sm" onClick={remove}>
        <IconTrash />
    </Button>
)

// ok: ui-icon-button-needs-a-name
const QuillIconChildNamed = (
    <Button size="icon-sm" aria-label="Delete filter" tooltip="Delete filter" onClick={remove}>
        <IconTrash />
    </Button>
)

// ok: ui-icon-button-needs-a-name
const QuillRendered = <DropdownMenuTrigger aria-label="More" render={<Button size="icon" />} />

// ruleid: ui-icon-button-needs-a-name
const DisabledReasonOnly = <LemonButton icon={<IconTrash />} disabledReason={reason} onClick={remove} />

// ok: ui-icon-button-needs-a-name
const ExpressionChild = (
    <LemonButton icon={<IconPlusSmall />} onClick={addGoalLine}>
        {isBIVisualization ? 'Add reference line' : 'Add goal line'}
    </LemonButton>
)
