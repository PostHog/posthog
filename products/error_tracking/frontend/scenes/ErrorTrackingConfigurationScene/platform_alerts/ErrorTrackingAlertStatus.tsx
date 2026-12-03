import { IconBug, IconCheckCircle, IconCircleDashed, IconClock, IconPause, IconXCircle } from '@posthog/icons'
import { LemonTag, LemonTagType } from '@posthog/lemon-ui'

import { IconErrorOutline } from 'lib/lemon-ui/icons'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { PlatformAlertConfigurationApi } from 'products/alerts_platform/frontend/generated/api.schemas'

const STATUS = {
    broken: { label: 'Broken', tag: 'danger', icon: <IconBug className="text-warning" /> },
    errored: { label: 'Errored', tag: 'danger', icon: <IconXCircle className="text-warning" /> },
    firing: { label: 'Firing', tag: 'danger', icon: <IconErrorOutline className="text-danger" /> },
    snoozed: { label: 'Snoozed', tag: 'muted', icon: <IconClock className="text-muted" /> },
    not_firing: { label: 'OK', tag: 'success', icon: <IconCheckCircle className="text-success" /> },
    disabled: { label: 'Disabled', tag: 'muted', icon: <IconPause className="text-muted" /> },
    not_checked: { label: 'Not checked yet', tag: 'default', icon: <IconCircleDashed className="text-muted" /> },
} satisfies Record<string, { label: string; tag: LemonTagType; icon: JSX.Element }>

const STATE_PRIORITY = ['broken', 'errored', 'firing', 'snoozed', 'not_firing'] as const

export function ErrorTrackingAlertStatus({ alert }: { alert: PlatformAlertConfigurationApi }): JSX.Element {
    const quill = useQuillSurface()
    const state = !alert.enabled
        ? 'disabled'
        : alert.check_status !== 'ok'
          ? alert.check_status
          : (STATE_PRIORITY.find((state) => alert.alerts.some((group) => group.state === state)) ??
            (alert.last_checked_at ? 'not_firing' : 'not_checked'))
    const status = STATUS[state]
    return quill ? (
        <span className="flex items-center gap-1 whitespace-nowrap" data-attr={`platform-alert-state-summary-${state}`}>
            <span className="flex text-base">{status.icon}</span>
            <span>{status.label}</span>
        </span>
    ) : (
        <LemonTag type={status.tag}>{status.label}</LemonTag>
    )
}
