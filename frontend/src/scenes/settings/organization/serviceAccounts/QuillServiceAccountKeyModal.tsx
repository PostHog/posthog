import { useActions, useValues } from 'kea'

import { Button, Dialog, DialogBody, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@posthog/quill'

import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { QuillServiceAccountKeyConfirmation } from './QuillServiceAccountKeyConfirmation'
import { QuillServiceAccountKeyForm } from './QuillServiceAccountKeyForm'
import { ServiceAccountKeyReady } from './ServiceAccountKeyReady'
import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'

export function QuillServiceAccountKeyModal(props: ServiceAccountLogicProps): JSX.Element {
    const { keyView, isKeySubmitting, keyModalTitle, keySubmitLabel } = useValues(serviceAccountLogic(props))
    const { finishKeyAction, submitKeyForm, submitKeyAction } = useActions(serviceAccountLogic(props))
    return (
        <QuillSurfaceContext.Provider value>
            <Dialog open={keyView !== 'list'} onOpenChange={(open) => !open && !isKeySubmitting && finishKeyAction()}>
                <DialogContent size="wide" showCloseButton={!isKeySubmitting}>
                    <DialogHeader>
                        <DialogTitle>{keyModalTitle}</DialogTitle>
                    </DialogHeader>
                    <DialogBody>
                        {keyView === 'secret' ? (
                            <ServiceAccountKeyReady {...props} />
                        ) : keyView === 'roll' || keyView === 'delete' ? (
                            <QuillServiceAccountKeyConfirmation {...props} />
                        ) : (
                            <QuillServiceAccountKeyForm {...props} />
                        )}
                    </DialogBody>
                    <DialogFooter>
                        {keyView === 'secret' ? (
                            <Button variant="primary" onClick={finishKeyAction}>
                                Done
                            </Button>
                        ) : (
                            <>
                                <Button variant="outline" onClick={finishKeyAction} disabled={isKeySubmitting}>
                                    Cancel
                                </Button>
                                <Button
                                    variant={keyView === 'delete' || keyView === 'roll' ? 'destructive' : 'primary'}
                                    onClick={() => (keyView === 'form' ? submitKeyForm() : submitKeyAction())}
                                    loading={isKeySubmitting}
                                    data-attr="service-account-key-submit"
                                >
                                    {keySubmitLabel}
                                </Button>
                            </>
                        )}
                    </DialogFooter>
                </DialogContent>
            </Dialog>
        </QuillSurfaceContext.Provider>
    )
}
