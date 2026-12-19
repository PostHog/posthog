import { useActions, useValues } from 'kea'
import { Field as KeaField, Form } from 'kea-forms'

import {
    Button,
    Dialog,
    DialogBody,
    DialogContent,
    DialogFooter,
    DialogHeader,
    DialogTitle,
    Field,
    FieldError,
    FieldLabel,
    Input,
    Text,
} from '@posthog/quill'

import { ServiceAccountsLogicProps, serviceAccountsLogic } from './serviceAccountsLogic'

export function QuillRenameServiceAccountModal(props: ServiceAccountsLogicProps): JSX.Element {
    const logic = serviceAccountsLogic(props)
    const { renamingAccount, isAccountRenameSubmitting, renameError } = useValues(logic)
    const { cancelRename, submitAccountRename } = useActions(logic)

    return (
        <Dialog open={!!renamingAccount} onOpenChange={(open) => !open && !isAccountRenameSubmitting && cancelRename()}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Rename service account</DialogTitle>
                </DialogHeader>
                <DialogBody>
                    <Form
                        logic={serviceAccountsLogic}
                        props={props}
                        formKey="accountRename"
                        enableFormOnSubmit
                        className="flex flex-col gap-4"
                    >
                        <KeaField name="name" noStyle>
                            {({ value, onChange, error }) => (
                                <Field data-invalid={!!error}>
                                    <FieldLabel htmlFor="service-account-rename">Name</FieldLabel>
                                    <Input
                                        id="service-account-rename"
                                        autoFocus
                                        maxLength={150}
                                        value={value}
                                        onChange={(event) => onChange(event.target.value)}
                                        disabled={isAccountRenameSubmitting}
                                    />
                                    {error && <FieldError>{error}</FieldError>}
                                </Field>
                            )}
                        </KeaField>
                        {renameError && (
                            <Text size="xs" role="alert">
                                {renameError}
                            </Text>
                        )}
                    </Form>
                </DialogBody>
                <DialogFooter>
                    <Button variant="outline" onClick={cancelRename} disabled={isAccountRenameSubmitting}>
                        Cancel
                    </Button>
                    <Button
                        variant="primary"
                        onClick={submitAccountRename}
                        loading={isAccountRenameSubmitting}
                        data-attr="service-account-rename-submit"
                    >
                        Rename
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    )
}
