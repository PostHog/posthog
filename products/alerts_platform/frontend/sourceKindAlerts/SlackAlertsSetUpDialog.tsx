import { useActions, useValues } from 'kea'

import {
    Button,
    Credenza,
    CredenzaBody,
    CredenzaClose,
    CredenzaContent,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Field,
    FieldDescription,
    FieldLabel,
} from '@posthog/quill'

import { SlackChannelPicker } from 'lib/integrations/SlackIntegrationHelpers'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { SlackAlertsRowLogicProps, slackAlertsRowLogic } from './slackAlertsRowLogic'
import { dataAttrPrefix } from './sourceKindAlertsLogic'

export function SlackAlertsSetUpDialog({ logicProps }: { logicProps: SlackAlertsRowLogicProps }): JSX.Element | null {
    const logic = slackAlertsRowLogic(logicProps)
    const { setUpOpen, setUpChannel, submittingSetUp, slackIntegrations } = useValues(logic)
    const { closeSetUp, setSetUpChannel, submitSetUp } = useActions(logic)
    const workspace = slackIntegrations?.[0]
    const attr = dataAttrPrefix(logicProps.analyticsNoun)

    if (!setUpOpen || !workspace) {
        return null
    }

    return (
        <Credenza
            open
            onOpenChange={(open: boolean) => {
                if (!open && !submittingSetUp) {
                    closeSetUp()
                }
            }}
        >
            <CredenzaContent data-attr={`${attr}-set-up-dialog`}>
                <CredenzaHeader>
                    <CredenzaTitle>Send failures to Slack</CredenzaTitle>
                </CredenzaHeader>
                <CredenzaBody>
                    <Field>
                        <FieldLabel>Channel</FieldLabel>
                        <QuillSurfaceContext.Provider value>
                            <SlackChannelPicker
                                integration={workspace}
                                value={setUpChannel ?? undefined}
                                onChange={setSetUpChannel}
                            />
                        </QuillSurfaceContext.Provider>
                        <FieldDescription>
                            Private channel missing? Invite @PostHog to it, then refresh.
                        </FieldDescription>
                    </Field>
                </CredenzaBody>
                <CredenzaFooter>
                    <CredenzaClose
                        render={
                            <Button
                                variant="outline"
                                disabledReason={submittingSetUp ? 'Saving the alert' : undefined}
                                data-attr={`${attr}-set-up-cancel`}
                            />
                        }
                    >
                        Cancel
                    </CredenzaClose>
                    <Button
                        variant="primary"
                        onClick={submitSetUp}
                        loading={submittingSetUp}
                        disabledReason={setUpChannel ? undefined : 'Pick a channel'}
                        data-attr={`${attr}-set-up-save`}
                    >
                        Send failures here
                    </Button>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    )
}
