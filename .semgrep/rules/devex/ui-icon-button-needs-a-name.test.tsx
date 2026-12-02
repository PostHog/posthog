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

// ok: ui-icon-button-needs-a-name
const QuillIconWithText = (
    <Button size="icon">
        <span className="sr-only">Close</span>
    </Button>
)

// ok: ui-icon-button-needs-a-name
const ExpressionChild = (
    <LemonButton icon={<IconPlusSmall />} onClick={addGoalLine}>
        {isBIVisualization ? 'Add reference line' : 'Add goal line'}
    </LemonButton>
)
