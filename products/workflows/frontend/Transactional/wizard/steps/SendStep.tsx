import { useActions, useValues } from 'kea'

import { LemonBanner, LemonButton, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { senderFrom } from 'scenes/hog-functions/email-templater/emailSenderFields'
import { userLogic } from 'scenes/userLogic'

import { testSenderResultBanner } from '../../../TemplateLibrary/emailTestFlow'
import { TransactionalEmailApiExample } from '../../../TemplateLibrary/TransactionalEmailApiExample'
import { transactionalEmailWizardLogic } from '../transactionalEmailWizardLogic'

export function SendStep(): JSX.Element {
    const { draft, senders, variables, sendsFromTestSender, testSendResult, testSendResultLoading } =
        useValues(transactionalEmailWizardLogic)
    const { sendTestEmail } = useActions(transactionalEmailWizardLogic)
    const { user } = useValues(userLogic)
    const from = senderFrom(draft.email)
    const sender = senders.find((candidate) => candidate.id === from.integrationId)

    return (
        <div className="flex flex-col gap-4 max-w-200">
            <dl className="grid grid-cols-[8rem_minmax(0,1fr)] gap-x-4 gap-y-1 m-0 border rounded p-3">
                <dt className="text-secondary">Name</dt>
                <dd className="m-0 flex gap-2 items-center flex-wrap">
                    {draft.name}
                    {draft.sensitive ? (
                        <Tooltip
                            title={
                                draft.clickTrackingEnabled
                                    ? 'PostHog keeps no copy of what each email contained. Link click tracking is on and records only the site address of a clicked link.'
                                    : 'PostHog keeps no copy of what each email contained, and link click tracking is off.'
                            }
                        >
                            <LemonTag type="highlight">Sensitive</LemonTag>
                        </Tooltip>
                    ) : null}
                </dd>
                <dt className="text-secondary">From</dt>
                <dd className="m-0 truncate">
                    {sendsFromTestSender ? 'PostHog test sender' : from.email || sender?.config?.email}
                </dd>
                <dt className="text-secondary">Subject</dt>
                <dd className="m-0 truncate">{draft.email.subject}</dd>
                <dt className="text-secondary">Variables</dt>
                <dd className="m-0 flex gap-1 flex-wrap">
                    {variables.length ? variables.map((name) => <code key={name}>{name}</code>) : 'None'}
                </dd>
            </dl>
            {sendsFromTestSender ? (
                <div className="flex flex-col gap-2 items-start">
                    <div className="flex gap-2 items-center flex-wrap">
                        <LemonButton
                            type="secondary"
                            onClick={sendTestEmail}
                            loading={testSendResultLoading}
                            disabledReason={
                                draft.sensitive
                                    ? "The PostHog test sender can't send sensitive emails, because it keeps a copy of each email."
                                    : undefined
                            }
                            data-attr="transactional-email-wizard-send-test"
                        >
                            Send me a test
                        </LemonButton>
                        <span className="text-secondary">
                            Sends to {user?.email} from the PostHog test sender. Variables show their names.
                        </span>
                    </div>
                    {testSendResult ? (
                        <LemonBanner className="w-full max-w-200" {...testSenderResultBanner(testSendResult)} />
                    ) : null}
                </div>
            ) : null}
            {sendsFromTestSender ? (
                <div className="flex flex-col gap-1">
                    <h3 className="m-0">Before you can send it from your code</h3>
                    <ol className="list-decimal pl-6 m-0 flex flex-col gap-1">
                        <li>Save the email. It opens on its own page.</li>
                        <li>Set up a sending domain and verify it.</li>
                        <li>On the email's API tab, select Make transactional. You then get the API call.</li>
                    </ol>
                </div>
            ) : (
                <>
                    <TransactionalEmailApiExample templateId="TEMPLATE_ID" variables={variables} />
                    <ul className="list-disc pl-6 m-0 flex flex-col gap-1 text-secondary">
                        <li>
                            <code>TEMPLATE_ID</code> is filled in on the email's page once you create it.
                        </li>
                        <li>Transactional emails ignore marketing opt-outs, so don't use them for marketing.</li>
                        <li>Later edits save as a draft until you publish them.</li>
                        <li>An email created here stays transactional.</li>
                    </ul>
                </>
            )}
        </div>
    )
}
