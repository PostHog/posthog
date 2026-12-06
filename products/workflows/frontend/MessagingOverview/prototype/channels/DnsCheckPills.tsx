// PROTOTYPE (throwaway): one pill per DNS check of an email domain.
import { IconCheck, IconClock, IconWarning } from '@posthog/icons'
import { LemonTag, Tooltip } from '@posthog/lemon-ui'

import { DnsCheck } from './domainChecks'

const STATE = {
    pass: { type: 'success', icon: <IconCheck />, help: 'Found and correct' },
    pending: { type: 'warning', icon: <IconClock />, help: 'Not found yet. DNS changes can take up to 72 hours.' },
    missing: { type: 'danger', icon: <IconWarning />, help: 'Missing. Add the record with your DNS provider.' },
} as const

export function DnsCheckPills({ checks }: { checks: DnsCheck[] }): JSX.Element {
    return (
        <span className="flex flex-wrap items-center gap-1" data-attr="prototype-dns-pills">
            {checks.map((check) => (
                <Tooltip key={check.key} title={`${check.label}: ${STATE[check.state].help}`}>
                    <LemonTag size="small" type={STATE[check.state].type} icon={STATE[check.state].icon}>
                        {check.label}
                    </LemonTag>
                </Tooltip>
            ))}
        </span>
    )
}
