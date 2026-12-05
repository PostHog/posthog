import { useActions, useValues } from 'kea'

import { Button, Popover, PopoverContent, Text } from '@posthog/quill'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { Popover as LemonPopover } from 'lib/lemon-ui/Popover'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { notebookDataframeHintLogic } from './notebookDataframeHintLogic'

const HINT_TITLE = 'Store your output to reuse it in a following node'
const HINT_DESCRIPTION =
    'A named output becomes a dataframe later cells can read. SQL nodes read it as a table name. Python nodes read it as a regular variable.'

export function NotebookDataframeHintPopover({
    nodeId,
    notebookShortId,
    referenceElement,
}: {
    nodeId: string
    notebookShortId: string
    referenceElement: HTMLElement | null
}): JSX.Element {
    const logic = notebookDataframeHintLogic({ shortId: notebookShortId })
    const { hintNodeId } = useValues(logic)
    const { dismissHint } = useActions(logic)
    const quillSurface = useQuillSurface()
    const visible = hintNodeId === nodeId && !!referenceElement

    if (quillSurface) {
        return (
            <Popover
                open={visible}
                onOpenChange={(open) => {
                    if (!open) {
                        dismissHint()
                    }
                }}
            >
                <PopoverContent anchor={referenceElement} side="top" align="start" className="max-w-80 gap-2">
                    <Text size="xs" weight="semibold" className="m-0">
                        {HINT_TITLE}
                    </Text>
                    <Text size="xs" variant="muted" className="m-0">
                        {HINT_DESCRIPTION}
                    </Text>
                    <Button
                        variant="primary"
                        className="self-start"
                        data-attr="notebook-dataframe-hint-dismiss"
                        onClick={dismissHint}
                    >
                        Got it
                    </Button>
                </PopoverContent>
            </Popover>
        )
    }

    return (
        <LemonPopover
            visible={visible}
            referenceElement={referenceElement}
            placement="top-start"
            onClickOutside={dismissHint}
            overlay={
                <div className="flex max-w-80 flex-col gap-2">
                    <p className="m-0 font-semibold">{HINT_TITLE}</p>
                    <p className="m-0 text-muted">{HINT_DESCRIPTION}</p>
                    <LemonButton
                        type="primary"
                        size="small"
                        className="self-start"
                        data-attr="notebook-dataframe-hint-dismiss"
                        onClick={dismissHint}
                    >
                        Got it
                    </LemonButton>
                </div>
            }
        />
    )
}
