import { useActions, useValues } from 'kea'

import { Button, Dialog, DialogBody, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@posthog/quill'

import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { QuillServiceAccountKeyForm } from './QuillServiceAccountKeyForm'
import { ServiceAccountKeyReady } from './ServiceAccountKeyReady'
import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'

export function QuillCreateServiceAccountKeyModal(props: ServiceAccountLogicProps): JSX.Element {
    const { keyView, isKeyFormSubmitting } = useValues(serviceAccountLogic(props))
    const { finishKeyAction, submitKeyForm } = useActions(serviceAccountLogic(props))
    return (
        <QuillSurfaceContext.Provider value>
            <Dialog
                open={keyView !== 'list'}
                onOpenChange={(open) => !open && !isKeyFormSubmitting && finishKeyAction()}
            >
                <DialogContent size="wide" showCloseButton={!isKeyFormSubmitting}>
                    <DialogHeader>
                        <DialogTitle>{keyView === 'secret' ? 'API key created' : 'Create API key'}</DialogTitle>
                    </DialogHeader>
                    <DialogBody>
                        {keyView === 'secret' ? (
                            <ServiceAccountKeyReady {...props} />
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
                                <Button variant="outline" onClick={finishKeyAction} disabled={isKeyFormSubmitting}>
                                    Cancel
                                </Button>
                                <Button
                                    variant="primary"
                                    onClick={submitKeyForm}
                                    loading={isKeyFormSubmitting}
                                    data-attr="service-account-key-submit"
                                >
                                    Create API key
                                </Button>
                            </>
                        )}
                    </DialogFooter>
                </DialogContent>
            </Dialog>
        </QuillSurfaceContext.Provider>
    )
}
