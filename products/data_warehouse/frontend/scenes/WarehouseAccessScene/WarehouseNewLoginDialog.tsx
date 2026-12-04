import { useActions, useValues } from 'kea'

import {
    Button,
    Callout,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Dialog,
    DialogBody,
    DialogClose,
    DialogContent,
    DialogDescription,
    DialogFooter,
    DialogHeader,
    DialogTitle,
    Input,
    Label,
    Text,
} from '@posthog/quill'

import { warehouseLoginsLogic } from './warehouseLoginsLogic'

export function WarehouseNewLoginDialog(): JSX.Element {
    const { newLoginOpen, newLoginName, newLoginNameError, isCreating } = useValues(warehouseLoginsLogic)
    const { closeNewLogin, setNewLoginName, createLogin } = useActions(warehouseLoginsLogic)
    const canCreate = newLoginName !== '' && newLoginNameError === null

    return (
        <Dialog
            open={newLoginOpen}
            onOpenChange={(open) => {
                if (!open && !isCreating) {
                    closeNewLogin()
                }
            }}
        >
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>New login</DialogTitle>
                    <DialogDescription>
                        Create a named login to connect a tool to the warehouse through Trino.
                    </DialogDescription>
                </DialogHeader>
                <DialogBody className="flex flex-col gap-4">
                    <Callout tone="warning">
                        <CalloutIcon />
                        <CalloutContent>
                            <CalloutDescription>
                                A full-access login can read and write every project in the warehouse.
                            </CalloutDescription>
                        </CalloutContent>
                    </Callout>
                    <form
                        className="flex flex-col gap-1"
                        onSubmit={(event) => {
                            event.preventDefault()
                            if (canCreate && !isCreating) {
                                createLogin()
                            }
                        }}
                    >
                        <Label htmlFor="new-login-name">Name</Label>
                        <Input
                            id="new-login-name"
                            className="font-mono"
                            placeholder="analytics_tool"
                            autoComplete="off"
                            autoFocus
                            value={newLoginName}
                            aria-invalid={newLoginNameError !== null}
                            onChange={(event) => setNewLoginName(event.target.value)}
                            data-attr="warehouse-access-login-name"
                        />
                        <Text size="xs" variant={newLoginNameError ? 'destructive' : 'muted'}>
                            {newLoginNameError ??
                                'Letters, numbers, underscores and hyphens, up to 63 characters. The password is shown once.'}
                        </Text>
                    </form>
                </DialogBody>
                <DialogFooter>
                    <DialogClose render={<Button variant="outline" />}>Cancel</DialogClose>
                    <Button
                        variant="primary"
                        loading={isCreating}
                        disabled={!canCreate}
                        onClick={() => createLogin()}
                        data-attr="warehouse-access-login-create"
                    >
                        Create login
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    )
}
