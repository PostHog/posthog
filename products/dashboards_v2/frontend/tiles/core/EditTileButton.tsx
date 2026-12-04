import './EditTileButton.css'

import { IconPencil } from '@posthog/icons'
import { Button } from '@posthog/quill'

export type TileEditControl = {
    open: () => void
    disabledReason: string | null
}

export function EditTileButton({ control }: { control: TileEditControl }): JSX.Element {
    return (
        <Button
            size="icon-xs"
            tooltip="Edit"
            disabledReason={control.disabledReason ?? undefined}
            aria-label="Edit"
            data-attr="dashboard-v2-tile-edit"
            onClick={control.open}
        >
            <IconPencil className="EditTileButton__icon" />
        </Button>
    )
}
