import { useState } from 'react'

import { IconChevronDown, IconClock, IconTrends } from '@posthog/icons'
import { Badge, Button, Item, ItemActions, ItemContent, ItemMedia, ItemTitle, Text, cn } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'

import type { SignalReportCheckApi, SignalReportStatusEnumApi } from 'products/signals/frontend/generated/api.schemas'

import { buildReportCheckRows, monitoringPeriodLabel } from '../reportCheckPresentation'

type BadgeVariant = 'default' | 'info' | 'success' | 'warning' | 'destructive'

const TAG_BADGE_VARIANTS: Partial<Record<string, BadgeVariant>> = {
    primary: 'info',
    info: 'info',
    success: 'success',
    warning: 'warning',
    danger: 'destructive',
}

// The phases that still wait for the window to end, so the final check is still ahead.
const AWAITING_FINAL_CHECK = new Set(['monitoring', 'scheduled', 'due', 'no_interim_measurements', 'waiting'])

export function ReportCheckItem({
    check,
    reportStatus,
}: {
    check: SignalReportCheckApi
    reportStatus: SignalReportStatusEnumApi
}): JSX.Element {
    const [rationaleOpen, setRationaleOpen] = useState(false)
    const [row] = buildReportCheckRows([check], new Map(), reportStatus)
    const timing = check.monitoring_timing
    const phase = timing ? (timing.final_verification_state ?? timing.state) : null
    const endsAt = timing?.ends_at ?? null
    const finalCheckAhead =
        reportStatus === 'monitoring' &&
        !!phase &&
        AWAITING_FINAL_CHECK.has(phase) &&
        !!endsAt &&
        Date.parse(endsAt) > Date.now()
    const rationaleId = `inbox-report-check-rationale-${check.id}`

    return (
        <Item variant="outline" size="sm" className="items-start" data-attr="inbox-report-check">
            <ItemMedia variant="icon">{check.kind === 'agent' ? <IconClock /> : <IconTrends />}</ItemMedia>
            <ItemContent className="min-w-0 gap-1">
                <ItemTitle>{check.title}</ItemTitle>
                <Text
                    size="xs"
                    variant="muted"
                    render={<div />}
                    className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5"
                >
                    <span>{check.kind === 'agent' ? 'An agent reads the evidence' : 'Compares a metric'}</span>
                    {check.soak_minutes != null && (
                        <>
                            <span aria-hidden>·</span>
                            <span>{`Observes for ${monitoringPeriodLabel(check.soak_minutes)}`}</span>
                        </>
                    )}
                    {finalCheckAhead && endsAt ? (
                        <>
                            <span aria-hidden>·</span>
                            <span>Final check</span>
                            <TZLabel time={endsAt} />
                        </>
                    ) : (
                        row.detail && (
                            <>
                                <span aria-hidden>·</span>
                                <span>{row.detail}</span>
                            </>
                        )
                    )}
                </Text>
                {check.rationale && (
                    <Button
                        variant="link-muted"
                        size="sm"
                        className="-ms-2 self-start"
                        aria-expanded={rationaleOpen}
                        aria-controls={rationaleId}
                        onClick={() => setRationaleOpen(!rationaleOpen)}
                        data-attr="inbox-report-check-rationale"
                    >
                        Why this check
                        <IconChevronDown
                            className={cn('transition-transform duration-200', rationaleOpen && 'rotate-180')}
                        />
                    </Button>
                )}
                {rationaleOpen && (
                    <Text
                        id={rationaleId}
                        size="xs"
                        variant="muted"
                        render={<p className="m-0" />}
                        className="leading-relaxed"
                    >
                        {check.rationale}
                    </Text>
                )}
            </ItemContent>
            <ItemActions className="self-start">
                <Badge variant={TAG_BADGE_VARIANTS[row.tag.type] ?? 'default'}>{row.tag.label}</Badge>
            </ItemActions>
        </Item>
    )
}
