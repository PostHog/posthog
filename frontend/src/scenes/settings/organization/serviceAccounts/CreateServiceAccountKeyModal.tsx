import { useActions, useValues } from 'kea'

import { LemonButton, LemonModal } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { QuillCreateServiceAccountKeyModal } from './QuillCreateServiceAccountKeyModal'
import { ServiceAccountKeyForm } from './ServiceAccountKeyForm'
import { ServiceAccountKeyReady } from './ServiceAccountKeyReady'
import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'

export function CreateServiceAccountKeyModal(props: ServiceAccountLogicProps): JSX.Element {
    const { keyView, isKeyFormSubmitting } = useValues(serviceAccountLogic(props))
    const { finishKeyAction, submitKeyForm } = useActions(serviceAccountLogic(props))
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    if (todayRailNav) {
        return <QuillCreateServiceAccountKeyModal {...props} />
    }
    return (
        <LemonModal
            isOpen={keyView !== 'list'}
            onClose={finishKeyAction}
            closable={!isKeyFormSubmitting}
            title={keyView === 'secret' ? 'API key created' : 'Create API key'}
            width={800}
            footer={
                keyView === 'secret' ? (
                    <LemonButton type="primary" onClick={finishKeyAction}>
                        Done
                    </LemonButton>
                ) : (
                    <>
                        <LemonButton type="secondary" onClick={finishKeyAction} disabled={isKeyFormSubmitting}>
                            Cancel
                        </LemonButton>
                        <LemonButton
                            type="primary"
                            onClick={submitKeyForm}
                            loading={isKeyFormSubmitting}
                            data-attr="service-account-key-submit"
                        >
                            Create API key
                        </LemonButton>
                    </>
                )
            }
        >
            {keyView === 'secret' ? <ServiceAccountKeyReady {...props} /> : <ServiceAccountKeyForm {...props} />}
        </LemonModal>
    )
}
