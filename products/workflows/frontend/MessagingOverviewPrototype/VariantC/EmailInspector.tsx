// PROTOTYPE (throwaway): the right-hand inspector of Variant C.
import { IconPerson, IconRewindPlay, IconX } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { LINKS, SOURCE_LABEL, SentEmail } from '../prototypeData'
import { EmailPreview } from '../shared/EmailPreview'
import { EmailStatusTag } from '../shared/EmailStatusTag'

const SOURCE_LINK = { workflow: LINKS.workflows, broadcast: LINKS.broadcasts, transactional: LINKS.transactional }

export function EmailInspector({ email, onClose }: { email: SentEmail; onClose: () => void }): JSX.Element {
    const engaged = email.status === 'opened' || email.status === 'clicked'
    return (
        <aside className="flex flex-col gap-3 rounded border bg-surface-primary p-3 @min-[64rem]/main-content:sticky @min-[64rem]/main-content:top-4">
            <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                    <div className="flex items-center gap-2">
                        <span className="truncate text-sm font-semibold">{email.recipient}</span>
                        <EmailStatusTag status={email.status} />
                    </div>
                    <div className="truncate text-xs text-secondary">
                        {SOURCE_LABEL[email.source]} · {email.sourceName}
                    </div>
                </div>
                <LemonButton size="xsmall" icon={<IconX />} onClick={onClose} aria-label="Close inspector" />
            </div>
            <EmailPreview email={email} compact />
            <div className="flex flex-wrap gap-2 border-t pt-3">
                <LemonButton size="small" type="secondary" to={SOURCE_LINK[email.source]}>
                    Open {SOURCE_LABEL[email.source].toLowerCase()}
                </LemonButton>
                <LemonButton size="small" type="secondary" icon={<IconPerson />} to={LINKS.persons}>
                    View person
                </LemonButton>
                <LemonButton
                    size="small"
                    type="secondary"
                    icon={<IconRewindPlay />}
                    to={LINKS.replay}
                    disabledReason={engaged ? undefined : 'No session after this email yet'}
                >
                    Watch replay
                </LemonButton>
            </div>
        </aside>
    )
}
