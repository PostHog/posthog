import './hogWork.scss'
import './hogReports.scss'

import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { IconChevronRight, IconLetter, IconSearch } from '@posthog/icons'
import { Button, Switch } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { QuillAssistantMarkdown } from 'products/posthog_ai/frontend/api/primitives'
import { signalsScoutConfigUpdate } from 'products/signals/frontend/generated/api'

import type { HogScoutApi } from './generated/api.schemas'
import { hogLogic } from './hogLogic'
import { type HogSectionProps, hogUrl } from './hogSections'
import { hogsLogic } from './hogsLogic'
import { failureMessage } from './replica'

export function HogScoutPage(props: HogSectionProps & { scout: HogScoutApi }): JSX.Element {
    const { scout } = props
    const { state } = useValues(hogLogic({ project: props.project, hog: props.hog }))
    const { refresh } = useActions(hogsLogic({ project: props.project }))
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    return (
        <article className="HogsWorkDetail space-y-3">
            <header className="HogsRoutineHead">
                <span className="HogsRoutineTile">
                    <IconSearch />
                </span>
                <div>
                    <h3>{scout.name}</h3>
                    <small>Scout · {scout.enabled ? 'On' : 'Off'}</small>
                </div>
            </header>
            <div className="HogsReportDetail__controls">
                <Button
                    variant="outline"
                    size="sm"
                    render={
                        <LinkPrimitive
                            to={`/project/${props.project}/inbox/scouts/${encodeURIComponent(scout.skill_name)}`}
                        />
                    }
                >
                    Open scout in PostHog
                </Button>
                <Switch
                    size="sm"
                    checked={scout.enabled}
                    aria-label="Scout enabled"
                    disabled={busy}
                    onCheckedChange={async (enabled) => {
                        setBusy(true)
                        setError('')
                        try {
                            await signalsScoutConfigUpdate(String(props.project), scout.id, { enabled })
                            refresh()
                        } catch (e) {
                            setError(failureMessage(e, 'Could not update the scout. Try again.'))
                        } finally {
                            setBusy(false)
                        }
                    }}
                >
                    Enabled
                </Switch>
            </div>
            <h4>Recent findings</h4>
            <div className="HogsScoutFindings">
                {scout.reports.map((r) => {
                    const localThread = state?.threads.find((t) => t.report_sources?.external?.id === r.id)
                    return (
                        <article className="HogsScoutFinding" key={r.id}>
                            <span className="HogsRoutineTile">
                                <IconLetter />
                            </span>
                            <div>
                                <LinkPrimitive
                                    className="HogsScoutFinding__title"
                                    to={
                                        localThread
                                            ? hogUrl(props.hog, 'inbox', localThread.id)
                                            : `/project/${props.project}/inbox/reports/${r.id}`
                                    }
                                >
                                    {r.title}
                                </LinkPrimitive>
                                <div className="HogsScoutFinding__preview">
                                    <QuillAssistantMarkdown id={r.id} content={r.summary.split(/\n\s*\n/)[0]} />
                                </div>
                            </div>
                            <IconChevronRight />
                        </article>
                    )
                })}
            </div>
            {!scout.reports.length && <p className="HogsMuted">No findings yet.</p>}
            {error && <p role="alert">{error}</p>}
        </article>
    )
}
