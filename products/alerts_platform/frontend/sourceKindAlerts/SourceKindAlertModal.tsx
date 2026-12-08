import { LemonButton, LemonDivider, LemonModal } from '@posthog/lemon-ui'

import { dataAttrPrefix } from './sourceKindAlertsLogic'

export interface SourceKindAlertModalProps {
    isOpen: boolean
    editing: boolean
    submitting: boolean
    description: string
    analyticsNoun: string
    onClose: () => void
    onSubmit: () => void
    onDelete: () => void
    form: JSX.Element
    notifications: JSX.Element
}

export function SourceKindAlertModal({
    isOpen,
    editing,
    submitting,
    description,
    analyticsNoun,
    onClose,
    onSubmit,
    onDelete,
    form,
    notifications,
}: SourceKindAlertModalProps): JSX.Element {
    const attr = dataAttrPrefix(analyticsNoun)
    const savingReason = submitting ? 'Saving the alert' : undefined

    return (
        <LemonModal
            isOpen={isOpen}
            onClose={onClose}
            // Closing mid-save would unmount the notifications editor and drop the destinations a new alert still has to add.
            closable={!submitting}
            title={editing ? 'Edit alert' : 'New alert'}
            description={description}
            width={640}
            footer={
                <>
                    {editing ? (
                        <LemonButton
                            type="secondary"
                            status="danger"
                            className="mr-auto"
                            disabledReason={savingReason}
                            onClick={() => {
                                onClose()
                                onDelete()
                            }}
                            data-attr={`${attr}-modal-delete`}
                        >
                            Delete
                        </LemonButton>
                    ) : null}
                    <LemonButton
                        type="secondary"
                        onClick={onClose}
                        disabledReason={savingReason}
                        data-attr={`${attr}-modal-cancel`}
                    >
                        Cancel
                    </LemonButton>
                    <LemonButton
                        type="primary"
                        onClick={onSubmit}
                        loading={submitting}
                        data-attr={`${attr}-modal-save`}
                    >
                        {editing ? 'Save' : 'Create alert'}
                    </LemonButton>
                </>
            }
        >
            {form}
            <LemonDivider className="my-4" />
            {/* Mounted only while open, so a closed modal drops destinations a new alert never saved. */}
            {isOpen ? notifications : null}
        </LemonModal>
    )
}
