import './hogKnowledge.scss'

import { IconChevronRight, IconTrash } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { Link } from 'lib/lemon-ui/Link'

import type { HogFactApi, HogTopicStateApi } from './generated/api.schemas'
import { hogUrl } from './hogSections'
import { HogTime } from './HogTime'

const channels: Record<string, string> = { 'topic chat': 'chat', topic: 'the Hog' }

function factSource(fact: HogFactApi, popover: boolean): JSX.Element {
    const where = fact.provenance.source?.label || (channels[fact.provenance.via] ?? fact.provenance.via)
    return (
        <>
            {where && `From ${where} · `}
            <HogTime time={fact.provenance.at} popover={popover} />
        </>
    )
}

export function HogFactItem({
    fact,
    context,
    hog,
    open,
    busy,
    onToggle,
    onRemove,
}: {
    fact: HogFactApi
    context: HogTopicStateApi
    hog: string
    open: boolean
    busy: boolean
    onToggle: () => void
    onRemove: () => void
}): JSX.Element {
    const source = fact.provenance.thread ? context.threads.find((t) => t.id === fact.provenance.thread) : undefined
    const asked = source?.messages[0]?.id === source?.id && source?.messages[0]?.producer === 'User'
    const quote =
        source?.messages.find((m) => m.author === fact.provenance.author) ?? (asked ? source?.messages[0] : undefined)
    const evidence = fact.provenance.source?.url ? fact.provenance.source : null
    const replaces = context.topic.facts.filter((f) => f.superseded_by === fact.id)
    const sourceLink = source?.report_sources
        ? { to: hogUrl(hog, 'inbox', source.id), label: 'Open source report' }
        : source && asked
          ? { to: hogUrl(hog, 'chat', source.id), label: 'Open original request' }
          : null
    const expandable = !!source || !!evidence || replaces.length > 0
    const body = (
        <span className="HogsKnowledgeRow__body">
            <span className="HogsKnowledgeRow__text">{fact.text}</span>
            <span className="HogsKnowledgeRow__meta">{factSource(fact, !expandable)}</span>
        </span>
    )
    return (
        <div id={`hogs-fact-${fact.id}`} className="HogsListRow" data-selected={open ? '' : undefined}>
            <div className="HogsListRow__head">
                {expandable ? (
                    <button
                        type="button"
                        className="HogsListRow__main"
                        aria-expanded={open}
                        data-attr="hogs-fact-expand"
                        onClick={onToggle}
                    >
                        {body}
                        <IconChevronRight className="HogsListRow__chevron" />
                    </button>
                ) : (
                    <div className="HogsListRow__main">{body}</div>
                )}
                <Button
                    size="icon-sm"
                    variant="link-muted"
                    className="HogsListRow__action"
                    aria-label="Remove fact"
                    tooltip="Remove fact"
                    data-attr="hogs-fact-remove"
                    disabled={busy}
                    onClick={onRemove}
                >
                    <IconTrash />
                </Button>
            </div>
            {expandable && open && (
                <div className="HogsListRow__more">
                    {evidence && (
                        <Link to={evidence.url} target="_blank" data-attr="hogs-fact-evidence">
                            Open {evidence.label}
                        </Link>
                    )}
                    {source && (
                        <div>
                            {!quote && <p className="HogsListRow__label">{source.subject || source.summary}</p>}
                            {quote && (
                                <blockquote>
                                    {quote.text}
                                    <cite>{quote.author}</cite>
                                </blockquote>
                            )}
                            {sourceLink && <Link to={sourceLink.to}>{sourceLink.label}</Link>}
                        </div>
                    )}
                    {replaces.map((old) => (
                        <p key={old.id} className="HogsListRow__label">
                            Replaces “{old.text}”
                        </p>
                    ))}
                </div>
            )}
        </div>
    )
}
