import { useActions, useValues } from 'kea'

import { IconEllipsis } from '@posthog/icons'
import { LemonButton, LemonMenu } from '@posthog/lemon-ui'

import type { ServiceAccountAPIKeyApi } from '~/generated/core/api.schemas'

import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'
export function ServiceAccountKeyActions({
    apiKey,
    ...props
}: ServiceAccountLogicProps & { apiKey: ServiceAccountAPIKeyApi }): JSX.Element {
    const logic = serviceAccountLogic(props)
    const { account } = useValues(logic)
    const { startKeyEdit, startKeyDeletion, startKeyRoll } = useActions(logic)
    const label = `Actions for ${apiKey.label}`
    const rollDisabledReason = !account?.is_active ? 'Enable this service account before rolling a key.' : undefined

    return (
        <LemonMenu
            placement="bottom-end"
            items={[
                {
                    items: [
                        { label: 'Edit', onClick: () => startKeyEdit(apiKey), 'data-attr': 'service-account-key-edit' },
                        {
                            label: 'Roll',
                            onClick: () => startKeyRoll(apiKey),
                            disabledReason: rollDisabledReason,
                            'data-attr': 'service-account-key-roll',
                        },
                    ],
                },
                {
                    items: [
                        {
                            label: 'Delete',
                            status: 'danger',
                            onClick: () => startKeyDeletion(apiKey),
                            'data-attr': 'service-account-key-delete',
                        },
                    ],
                },
            ]}
        >
            <LemonButton icon={<IconEllipsis />} aria-label={label} size="small" className="my-0.5" />
        </LemonMenu>
    )
}
