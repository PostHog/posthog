import './hogsWorkspace.scss'
import './hogWork.scss'

import { useValues } from 'kea'

import { IconChevronRight, IconNewspaper, IconPlus } from '@posthog/icons'
import { Badge, Button, Collapsible, CollapsibleContent, CollapsibleTrigger } from '@posthog/quill'

import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'

import { HogFloat } from './HogFloat'
import { hogLogic } from './hogLogic'
import { type HogSectionProps, hogUrl } from './hogSections'
import { HogSectionSkeleton } from './HogSectionSkeleton'
import { HogThreadDetail } from './HogThreadDetail'
import { HogTime } from './HogTime'
import { reportThreads, unopenedScoutReports } from './hogWorkState'

export function HogInbox(props: HogSectionProps): JSX.Element {
    const { state } = useValues(hogLogic({ project: props.project, hog: props.hog }))
    if (!state) {
        return <HogSectionSkeleton shape="inbox" label="Loading inbox" />
    }
    const reports = reportThreads(state)
    const thread = reports.find((t) => t.id === props.item)
    if (thread) {
        return <HogThreadDetail key={thread.id} {...props} thread={thread} />
    }
    const unopened = unopenedScoutReports(state).sort((a, b) => b.filed_at.localeCompare(a.filed_at))
    const rows = (closed: boolean): JSX.Element[] =>
        reports
            .filter((t) => !!t.report_sources?.verdict === closed)
            .map((t) => (
                <button type="button" key={t.id} className="HogsReportRow" onClick={() => props.onItem(t.id)}>
                    <span className="HogsReportIcon" data-unseen={t.unseen}>
                        <IconNewspaper />
                    </span>
                    <span className="HogsReportText">
                        <strong>{t.subject}</strong>
                        <small>{t.report_sources?.verdict?.outcome ?? t.summary}</small>
                    </span>
                    {t.report_sources?.priority && <Badge>{t.report_sources.priority}</Badge>}
                    <small>
                        <HogTime time={t.updated_at} popover={false} />
                    </small>
                    <IconChevronRight />
                </button>
            ))
    const closedRows = rows(true)
    const empty = !reports.length && !unopened.length
    return (
        <section>
            {empty && (
                <div className="HogsWorkZero">
                    <HogFloat size={112} />
                    <h3>Waiting for the first report</h3>
                    <p>Agents send their reports here.</p>
                    <Button
                        variant="outline"
                        nativeButton={false}
                        render={<LinkPrimitive to={hogUrl(props.hog, 'sources')} />}
                    >
                        <IconPlus />
                        Add source
                    </Button>
                </div>
            )}
            {unopened.map((f) => (
                <Link key={f.id} className="HogsReportRow" to={`/project/${props.project}/inbox/reports/${f.id}`}>
                    <span className="HogsReportIcon">
                        <IconNewspaper />
                    </span>
                    <span className="HogsReportText">
                        <strong>{f.title}</strong>
                        <small>{f.summary}</small>
                    </span>
                    <small>
                        <HogTime time={f.filed_at} popover={false} />
                    </small>
                    <IconChevronRight />
                </Link>
            ))}
            {rows(false)}
            {closedRows.length > 0 && (
                <Collapsible variant="folder">
                    <CollapsibleTrigger>{closedRows.length} resolved or dismissed</CollapsibleTrigger>
                    <CollapsibleContent>{closedRows}</CollapsibleContent>
                </Collapsible>
            )}
        </section>
    )
}
