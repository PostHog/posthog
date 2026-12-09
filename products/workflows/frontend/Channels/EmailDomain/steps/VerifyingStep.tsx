import { useActions, useValues } from 'kea'

import { IconRefresh } from '@posthog/icons'
import { LemonBanner } from '@posthog/lemon-ui'

import { LemonProgress } from 'lib/lemon-ui/LemonProgress'

import { AgentSetupButton } from '../components/AgentSetupButton'
import { BigAction } from '../components/BigAction'
import { DnsHostLink } from '../components/DnsHostLink'
import { DnsRecordRows, RECORD_KIND_LABEL } from '../components/DnsRecordRows'
import { StepHeading } from '../components/StepHeading'
import { VerificationStepsStrip } from '../components/VerificationStepsStrip'
import { emailDomainAutoConfigureLogic } from '../emailDomainAutoConfigureLogic'
import { emailDomainLogic } from '../emailDomainLogic'
import { emailDomainManualSetupLogic } from '../emailDomainManualSetupLogic'
import { emailDomainStatusLogic } from '../emailDomainStatusLogic'
import { HedgehogHourglass, HedgehogPanic } from '../hoggies'

function Heading(): JSX.Element {
    const { status, pollingStopped, missingRecords, foundCount, expectedRecords, allRecordsFound, sendingStopped } =
        useValues(emailDomainStatusLogic)
    const { hostName } = useValues(emailDomainAutoConfigureLogic)
    const { recordsAdded } = useValues(emailDomainManualSetupLogic)
    const host = hostName ?? 'your DNS host'
    if (sendingStopped) {
        return (
            <StepHeading
                Hoggie={HedgehogPanic}
                title="Sending stopped"
                lead="Emails from this domain fail until its settings check out again. Make sure each setting below is in place, then check again."
            />
        )
    }
    if (status?.status === 'failed') {
        return (
            <StepHeading
                Hoggie={HedgehogPanic}
                title="Verification stopped"
                lead="The email provider gave up waiting for the settings. Check them once more, then restart verification."
            />
        )
    }
    if (pollingStopped && allRecordsFound && status?.status !== 'temporary_failure') {
        return (
            <StepHeading
                Hoggie={HedgehogHourglass}
                title="Your records are in place"
                lead="The email provider is still confirming them. This can take up to 72 hours. Check again to ask it now."
            />
        )
    }
    if (pollingStopped && allRecordsFound) {
        return (
            <StepHeading
                Hoggie={HedgehogPanic}
                title="The email provider can't confirm your records yet"
                lead={`Every record is in place at ${host}, but the provider reported a temporary problem. Check again in a few minutes.`}
            />
        )
    }
    if (pollingStopped) {
        const missing = missingRecords.length
        return (
            <StepHeading
                Hoggie={HedgehogPanic}
                title={missing === 1 ? 'One setting is still missing' : `${missing} settings are still missing`}
                lead={`We found ${foundCount} of ${expectedRecords.length}. Check the highlighted ones at ${host}, then check again.`}
            />
        )
    }
    return (
        <StepHeading
            Hoggie={HedgehogHourglass}
            busy
            title="Checking your settings…"
            lead={
                recordsAdded
                    ? 'DNS changes can take a few minutes to show up. You can leave this page and come back.'
                    : 'Some settings are already in place. We keep checking while this page is open.'
            }
        />
    )
}

function SecondaryActions(): JSX.Element {
    return (
        <div className="flex flex-wrap justify-center gap-1">
            <AgentSetupButton />
            <DnsHostLink />
        </div>
    )
}

function Actions(): JSX.Element {
    const { status, pollingStopped, sendingStopped, allRecordsFound, rechecking, restartResultLoading } =
        useValues(emailDomainStatusLogic)
    const { checkAgain, restartVerification } = useActions(emailDomainStatusLogic)
    if (status?.status === 'failed' && !sendingStopped) {
        return (
            <div className="flex flex-col items-center gap-2">
                <BigAction
                    icon={<IconRefresh />}
                    onClick={restartVerification}
                    loading={restartResultLoading}
                    disabledReason={restartResultLoading ? 'Restarting' : undefined}
                    data-attr="email-domain-restart-verification"
                >
                    Restart verification
                </BigAction>
                <SecondaryActions />
            </div>
        )
    }
    // A check can adopt the provider's current settings, which polling never does, so a stopped sender gets it at once.
    if (pollingStopped || sendingStopped) {
        return (
            <div className="flex flex-col items-center gap-2">
                {pollingStopped && !allRecordsFound && (
                    <LemonBanner type="warning" className="w-full">
                        Still waiting on DNS. We stopped checking automatically, so check again once you have added the
                        missing settings.
                    </LemonBanner>
                )}
                <BigAction
                    icon={<IconRefresh />}
                    onClick={checkAgain}
                    loading={rechecking || restartResultLoading}
                    disabledReason={rechecking || restartResultLoading ? 'Checking' : undefined}
                    data-attr="email-domain-check-again"
                >
                    Check again
                </BigAction>
                <SecondaryActions />
            </div>
        )
    }
    return <SecondaryActions />
}

export function VerifyingStep(): JSX.Element {
    const { status, pollingStopped, missingRecords, foundCount, records, expectedRecords, allRecordsFound } =
        useValues(emailDomainStatusLogic)
    const { verificationSteps } = useValues(emailDomainLogic)
    const stuck = (pollingStopped && !allRecordsFound) || status?.status === 'failed'
    const temporaryFailure = status?.status === 'temporary_failure'
    return (
        <div className="flex flex-col gap-8">
            <Heading />
            <div className="flex flex-col gap-2">
                <LemonProgress
                    percent={expectedRecords.length ? (foundCount / expectedRecords.length) * 100 : 0}
                    size="large"
                    strokeColor={stuck ? 'var(--danger)' : 'var(--success)'}
                    bgColor="var(--border-primary)"
                />
                <span className="text-sm text-secondary text-center">{`${foundCount} of ${expectedRecords.length} found`}</span>
            </div>
            <VerificationStepsStrip steps={verificationSteps} />
            {temporaryFailure && (
                <LemonBanner type="error">
                    {allRecordsFound ? (
                        <span>
                            Every setting is in place at your DNS host, but the email provider reported a temporary
                            problem confirming them.
                        </span>
                    ) : (
                        <span>{`The email provider could not find these settings: ${
                            missingRecords.map((record) => RECORD_KIND_LABEL[record.kind]).join(', ') || 'some of them'
                        }. Check them at your DNS host.`}</span>
                    )}
                    {!pollingStopped && <span> We keep checking.</span>}
                </LemonBanner>
            )}
            <Actions />
            <DnsRecordRows records={records} missing={missingRecords} showStatus />
        </div>
    )
}
