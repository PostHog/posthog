import { useActions, useValues } from 'kea'
import { type KeyboardEvent } from 'react'

import { IconSearch } from '@posthog/icons'
import { InputGroup, InputGroupAddon, InputGroupInput } from '@posthog/quill'

import { NotebookSelectButtonLogicProps, notebookSelectButtonLogic } from './notebookSelectButtonLogic'
import { QuillNotebookFilterMenu } from './QuillNotebookFilterMenu'

// A menu treats typed letters as jumps to a matching item, which would steal keys from the search field.
// Arrow down and escape still reach the menu, so the list stays reachable and the menu closes as usual.
function keepTypingInField(event: KeyboardEvent<HTMLInputElement>): void {
    if (event.key !== 'ArrowDown' && event.key !== 'Escape') {
        event.stopPropagation()
    }
}

interface QuillNotebookSearchHeaderProps {
    logicProps: NotebookSelectButtonLogicProps
    placeholder: string
}

export function QuillNotebookSearchHeader({ logicProps, placeholder }: QuillNotebookSearchHeaderProps): JSX.Element {
    const logic = notebookSelectButtonLogic(logicProps)
    const { searchQuery, createdBy } = useValues(logic)
    const { setSearchQuery, setCreatedBy } = useActions(logic)

    return (
        <div className="flex items-center gap-1 p-1">
            <InputGroup size="sm" className="flex-1">
                <InputGroupAddon align="inline-start">
                    <IconSearch />
                </InputGroupAddon>
                <InputGroupInput
                    placeholder={placeholder}
                    aria-label={placeholder}
                    value={searchQuery}
                    onChange={(event) => setSearchQuery(event.target.value)}
                    onKeyDown={keepTypingInField}
                    autoFocus
                />
            </InputGroup>
            <QuillNotebookFilterMenu createdBy={createdBy} setCreatedBy={setCreatedBy} />
        </div>
    )
}
