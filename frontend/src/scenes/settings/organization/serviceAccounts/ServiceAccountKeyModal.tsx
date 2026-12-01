import { useActions, useValues } from 'kea'

import { LemonButton, LemonModal } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { QuillServiceAccountKeyModal } from './QuillServiceAccountKeyModal'
import { ServiceAccountKeyConfirmation } from './ServiceAccountKeyConfirmation'
import { ServiceAccountKeyForm } from './ServiceAccountKeyForm'
import { ServiceAccountKeyReady } from './ServiceAccountKeyReady'
import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'

export function ServiceAccountKeyModal(props: ServiceAccountLogicProps): JSX.Element {
    const { keyView, isKeySubmitting, selectedKey, lastKeyOperation } = useValues(serviceAccountLogic(props))
    const title =
        keyView === 'secret'
            ? lastKeyOperation === 'roll'
                ? 'API key rolled'
                : 'API key created'
            : keyView === 'roll'
              ? `Roll API key "${selectedKey?.label}"?`
              : keyView === 'delete'
                ? `Delete API key "${selectedKey?.label}"?`
                : selectedKey
                  ? 'Edit API key'
                  : 'Create API key'
    const submitLabel =
        keyView === 'roll'
            ? 'Roll key'
            : keyView === 'delete'
              ? 'Delete key'
              : selectedKey
                ? 'Save changes'
                : 'Create API key'
    const { finishKeyAction, submitKeyForm, submitKeyAction } = useActions(serviceAccountLogic(props))
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    if (todayRailNav) {
        return <QuillServiceAccountKeyModal {...props} />
    }
    return (
        <LemonModal
            isOpen={keyView !== 'list'}
            onClose={finishKeyAction}
            closable={!isKeySubmitting}
            title={title}
            width={800}
            footer={
                keyView === 'secret' ? (
                    <LemonButton type="primary" onClick={finishKeyAction}>
                        Done
                    </LemonButton>
                ) : (
                    <>
                        <LemonButton type="secondary" onClick={finishKeyAction} disabled={isKeySubmitting}>
                            Cancel
                        </LemonButton>
                        <LemonButton
                            type="primary"
                            status={keyView === 'delete' || keyView === 'roll' ? 'danger' : 'default'}
                            onClick={() => (keyView === 'form' ? submitKeyForm() : submitKeyAction())}
                            loading={isKeySubmitting}
                            data-attr="service-account-key-submit"
                        >
                            {submitLabel}
                        </LemonButton>
                    </>
                )
            }
        >
            {keyView === 'secret' ? (
                <ServiceAccountKeyReady {...props} />
            ) : keyView === 'roll' || keyView === 'delete' ? (
                <ServiceAccountKeyConfirmation {...props} />
            ) : (
                <ServiceAccountKeyForm {...props} />
            )}
        </LemonModal>
    )
}
