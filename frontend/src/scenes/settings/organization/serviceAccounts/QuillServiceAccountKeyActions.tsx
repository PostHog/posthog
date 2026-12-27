import { useActions, useValues } from 'kea'

import { IconEllipsis } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuTrigger,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
} from '@posthog/quill'

import type { ServiceAccountAPIKeyApi } from '~/generated/core/api.schemas'

import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'
export function QuillServiceAccountKeyActions({
    apiKey,
    ...props
}: ServiceAccountLogicProps & { apiKey: ServiceAccountAPIKeyApi }): JSX.Element {
    const logic = serviceAccountLogic(props)
    const { account } = useValues(logic)
    const { startKeyEdit, startKeyDeletion, startKeyRoll } = useActions(logic)
    const label = `Actions for ${apiKey.label}`
    const rollDisabledReason = !account?.is_active ? 'Enable this service account before rolling a key.' : undefined

    return (
        <DropdownMenu>
            <DropdownMenuTrigger render={<Button size="icon" aria-label={label} tooltip={label} />}>
                <IconEllipsis />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
                <DropdownMenuItem onClick={() => startKeyEdit(apiKey)} data-attr="service-account-key-edit">
                    Edit
                </DropdownMenuItem>
                <DropdownMenuItem
                    onClick={() => startKeyRoll(apiKey)}
                    disabledReason={rollDisabledReason}
                    data-attr="service-account-key-roll"
                >
                    Roll…
                </DropdownMenuItem>
                <DropdownMenuSeparator />
                <DropdownMenuItem
                    variant="destructive"
                    onClick={() => startKeyDeletion(apiKey)}
                    data-attr="service-account-key-delete"
                >
                    Delete
                </DropdownMenuItem>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
