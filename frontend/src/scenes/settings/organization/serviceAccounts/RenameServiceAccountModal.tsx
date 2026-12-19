import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'

import { LemonBanner, LemonButton, LemonInput, LemonModal } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'

import { ServiceAccountsLogicProps, serviceAccountsLogic } from './serviceAccountsLogic'

export function RenameServiceAccountModal(props: ServiceAccountsLogicProps): JSX.Element {
    const logic = serviceAccountsLogic(props)
    const { renamingAccount, isAccountRenameSubmitting, renameError } = useValues(logic)
    const { cancelRename, submitAccountRename } = useActions(logic)

    return (
        <LemonModal
            title="Rename service account"
            isOpen={!!renamingAccount}
            onClose={() => !isAccountRenameSubmitting && cancelRename()}
            footer={
                <>
                    <LemonButton
                        type="secondary"
                        onClick={cancelRename}
                        disabledReason={isAccountRenameSubmitting ? 'Renaming service account' : undefined}
                    >
                        Cancel
                    </LemonButton>
                    <LemonButton
                        type="primary"
                        onClick={submitAccountRename}
                        loading={isAccountRenameSubmitting}
                        data-attr="service-account-rename-submit"
                    >
                        Rename
                    </LemonButton>
                </>
            }
        >
            <Form
                logic={serviceAccountsLogic}
                props={props}
                formKey="accountRename"
                enableFormOnSubmit
                className="space-y-4"
            >
                <LemonField name="name" label="Name">
                    <LemonInput autoFocus maxLength={150} disabled={isAccountRenameSubmitting} />
                </LemonField>
                {renameError && <LemonBanner type="error">{renameError}</LemonBanner>}
            </Form>
        </LemonModal>
    )
}
