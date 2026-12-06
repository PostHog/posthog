import { useActions } from 'kea'

import { IconPlus } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { createSpaceLogic } from './createSpaceLogic'

export function SpacesHeaderActions(): JSX.Element {
    const { openDialog } = useActions(createSpaceLogic)

    return (
        <Button variant="primary" onClick={() => openDialog('header')} data-attr="inbox-spaces-new-header">
            <IconPlus />
            New space
        </Button>
    )
}
