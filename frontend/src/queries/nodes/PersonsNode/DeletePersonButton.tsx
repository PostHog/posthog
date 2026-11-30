import { useActions } from 'kea'

import { IconTrash } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { PersonType } from '~/types'

import { personDeleteModalLogic } from 'products/persons/frontend/logics/personDeleteModalLogic'

interface DeletePersonButtonProps {
    person: PersonType | null
}
export function DeletePersonButton({ person }: DeletePersonButtonProps): JSX.Element {
    const { showPersonDeleteModal } = useActions(personDeleteModalLogic)
    const { loadData } = useActions(dataNodeLogic)
    const quillSurface = useQuillSurface()
    const onClick = person ? () => showPersonDeleteModal(person, () => loadData()) : undefined
    const disabledReason = person ? undefined : 'Add the Person or ID column to delete this person'

    if (quillSurface) {
        // A row action in a dense table: a quiet icon button. The confirmation dialog carries the warning.
        return (
            <Button
                size="icon-sm"
                aria-label="Delete person"
                tooltip="Delete person"
                onClick={onClick}
                disabledReason={disabledReason}
                data-attr="delete-person"
            >
                <IconTrash />
            </Button>
        )
    }

    return (
        <LemonButton
            onClick={onClick}
            disabledReason={disabledReason}
            icon={<IconTrash />}
            status="danger"
            size="small"
            data-attr="delete-person"
        />
    )
}
