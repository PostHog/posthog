import './hogsWorkspace.scss'
import './hogResources.scss'
import './hogWork.scss'

import { useValues } from 'kea'
import { useState } from 'react'
import { createPortal } from 'react-dom'

import { IconChevronRight, IconPlus } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { HogFloat } from './HogFloat'
import { currentFacts, hogContext, hogUrl } from './hogSections'
import { hogsLogic } from './hogsLogic'
import { HogSourceIcon } from './HogSourceIcon'
import { HogSourcePicker } from './HogSourcePicker'
import { Watch } from './hogSourceTypes'
import { useHogCommand } from './useHogCommand'
import { useHogHeaderActions } from './useHogHeaderActions'
const services: Record<string, string> = {
    posthog: 'PostHog',
    github: 'GitHub',
    topic: 'Hogs',
    slack: 'Slack',
    linear: 'Linear',
    gitlab: 'GitLab',
    jira: 'Jira',
}
const entities: Record<string, string> = {
    dashboard: 'dashboard',
    insight: 'insights',
    flag: 'feature_flags',
    experiment: 'experiments',
    cohort: 'cohorts',
    survey: 'surveys',
    notebook: 'notebooks',
    action: 'data-management/actions',
    event: 'data-management/events',
}

function sourceKind(kind: string): string {
    return (
        ({ topic: 'Hog', flag: 'Feature flag', repo: 'Repository' } as Record<string, string>)[kind] ??
        kind.charAt(0).toUpperCase() + kind.slice(1)
    )
}

export function HogSources({
    project,
    hog,
    item,
    onItem,
}: {
    project: number
    hog: string
    item?: string
    onItem?: (id: string | null) => void
}): JSX.Element {
    const header = useHogHeaderActions()
    const { hogs } = useValues(hogsLogic({ project }))
    const [localItem, setLocalItem] = useState<string | null>(null)
    const selected = onItem ? item : localItem
    const select = onItem ?? setLocalItem
    const snapshot = hogs?.[hog]
    const context = snapshot && hogContext(snapshot)
    const watches = (context?.topic.context_sources ?? []) as Watch[]
    const { run, busy, error } = useHogCommand(project, hog)
    const [picking, setPicking] = useState(false)
    const watch = watches.find((s) => s.id === selected || s.key === selected)
    if (selected && !picking) {
        const facts =
            watch && context ? currentFacts(context).filter((fact) => fact.provenance.via.includes(watch.label)) : []
        const target =
            watch?.connection === 'github'
                ? 'https://github.com/' + watch.key.split('/').map(encodeURIComponent).join('/')
                : watch?.connection === 'posthog' && entities[watch.kind]
                  ? '/project/' + project + '/' + entities[watch.kind] + '/' + encodeURIComponent(watch.key)
                  : watch?.connection === 'topic'
                    ? urls.hogsHog(watch.key)
                    : null
        return (
            <section className="HogsSources">
                {!onItem && <Button onClick={() => select(null)}>All sources</Button>}
                {watch ? (
                    <>
                        <div className="HogsSources__heading">
                            <div className="flex-1">
                                <h2>{watch.label}</h2>
                                <p>
                                    {sourceKind(watch.kind)} from {services[watch.connection] ?? watch.connection}
                                </p>
                            </div>
                            {target && (
                                <Button size="sm" variant="outline" nativeButton={false} render={<Link to={target} />}>
                                    Open in {services[watch.connection] ?? watch.connection}
                                </Button>
                            )}
                            <Button
                                size="sm"
                                variant="outline"
                                disabled={busy}
                                onClick={async () => {
                                    if (await run({ kind: 'RemoveContextSource', source: watch.id })) {
                                        select(null)
                                    }
                                }}
                            >
                                Unlink
                            </Button>
                        </div>
                        <h3>Facts from it</h3>
                        <div className="HogsSourceGroup">
                            {facts.length ? (
                                facts.map((f) => (
                                    <Link key={f.id} className="HogsSourceRow" to={hogUrl(hog, 'facts', f.id)}>
                                        {f.text}
                                    </Link>
                                ))
                            ) : (
                                <div className="HogsSourceEmpty">
                                    <strong>No facts from it yet</strong>
                                    <p>The agent adds facts here when it reads this source.</p>
                                </div>
                            )}
                        </div>
                    </>
                ) : (
                    <p>This source was unlinked.</p>
                )}
                {error && <p role="alert">{error}</p>}
            </section>
        )
    }
    if (picking) {
        return <HogSourcePicker project={project} hog={hog} watches={watches} onClose={() => setPicking(false)} />
    }
    const add = (
        <Button size="sm" variant="outline" onClick={() => setPicking(true)}>
            <IconPlus /> Add source
        </Button>
    )
    return (
        <section className="HogsSources HogsSection">
            {header ? createPortal(add, header) : add}
            {!watches.length ? (
                <div className="HogsWorkZero">
                    <HogFloat size={112} />
                    <h3>No sources yet</h3>
                    <p>Add a dashboard, flag, channel or repository the agent should read.</p>
                    <Button variant="outline" onClick={() => setPicking(true)}>
                        <IconPlus />
                        Add source
                    </Button>
                </div>
            ) : (
                [...new Set(watches.map((w) => w.connection))]
                    .sort((a, b) => {
                        const order = (c: string): number => (c === 'posthog' ? 0 : c === 'github' ? 1 : 2)
                        return order(a) - order(b) || (services[a] ?? a).localeCompare(services[b] ?? b)
                    })
                    .map((c) => (
                        <div key={c}>
                            <h3>{services[c] ?? c}</h3>
                            <div className="HogsSourceGroup">
                                {watches
                                    .filter((w) => w.connection === c)
                                    .map((s) => (
                                        <button
                                            key={s.id}
                                            type="button"
                                            className="HogsSourceRow"
                                            onClick={() => select(s.id)}
                                        >
                                            <HogSourceIcon connection={s.connection} />
                                            <span>
                                                <strong>{s.label}</strong>
                                                <small className="block text-muted">
                                                    {s.connection === 'github' ? 'Repository' : sourceKind(s.kind)}
                                                </small>
                                            </span>
                                            <IconChevronRight aria-hidden />
                                        </button>
                                    ))}
                            </div>
                        </div>
                    ))
            )}
            {error && <p role="alert">{error}</p>}
        </section>
    )
}
