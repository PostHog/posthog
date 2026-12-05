import './hogsWorkspace.scss'

import { useState } from 'react'

import {
    IconBell,
    IconChevronDown,
    IconChevronRight,
    IconDocument,
    IconFlag,
    IconLightBulb,
    IconListCheck,
    IconMessage,
    IconRewind,
    IconShield,
    IconSidePanel,
    IconDirectedGraph,
} from '@posthog/icons'
import { Button } from '@posthog/quill'

import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'

import { HogContext, HogSection, hogUrl, sectionItems, sections } from './hogSections'
import { reportThreads, useLiveTasks, visibleTask } from './hogWorkState'
import { useHogFiles } from './useHogFiles'

const icons = {
    needs: IconBell,
    tasks: IconListCheck,
    inbox: IconMessage,
    files: IconDocument,
    routines: IconRewind,
    mission: IconFlag,
    facts: IconLightBulb,
    sources: IconDirectedGraph,
    rules: IconShield,
}

function summary(
    context: HogContext,
    section: keyof typeof sections,
    count: number,
    liveTasks: ReadonlySet<string>
): string {
    if (section === 'needs') {
        return count ? `${count} waiting` : ''
    }
    if (section === 'tasks') {
        const running = context.tasks?.filter((t) => visibleTask(t) && liveTasks.has(t.id)).length
        if (running) {
            return `${running} running`
        }
    }
    if (section === 'inbox') {
        const unread = reportThreads(context).filter((t) => t.unseen).length
        if (unread) {
            return `${unread} new`
        }
    }
    if (section === 'mission') {
        return count ? `${count} ${count === 1 ? 'goal' : 'goals'}` : ''
    }
    if (section === 'routines') {
        return `${(context.topic.routines ?? []).filter((r) => r.enabled && r.backend === 'posthog').length + (context.scouts ?? []).filter((s) => s.enabled).length} on`
    }
    return String(count)
}

export function HogOverview({
    project,
    context,
    section,
    dismiss,
    navigate,
}: {
    project: number
    context: HogContext
    section: HogSection
    dismiss: () => void
    navigate: () => void
}): JSX.Element {
    const [expanded, setExpanded] = useState<Partial<Record<keyof typeof sections, boolean>>>({})
    const hog = context.topic.id
    const files = useHogFiles(project, hog)
    const liveTasks = useLiveTasks(project, hog)
    return (
        <aside className="HogsOverview" aria-label="Hog overview">
            <header>
                <h2>Overview</h2>
                <button type="button" className="HogsTool" onClick={dismiss} aria-label="Hide overview">
                    <IconSidePanel />
                </button>
            </header>
            <nav aria-label="Hog sections">
                {(Object.keys(sections) as (keyof typeof sections)[]).map((key) => {
                    const Icon = icons[key]
                    const items =
                        key === 'files'
                            ? (files.value ?? []).map(({ path }) => ({ id: path, label: path }))
                            : sectionItems(context, key)
                    const filesUnknown = key === 'files' && (!files.value || !!files.warning)
                    const filesFailed = key === 'files' && (!!files.error || !!files.warning)
                    return (
                        <div key={key} className="HogsOverview__group">
                            <div className="HogsOverview__row" data-active={section === key}>
                                <LinkPrimitive
                                    to={hogUrl(hog, key)}
                                    onClick={navigate}
                                    aria-current={section === key ? 'page' : undefined}
                                >
                                    <Icon />
                                    <span>{sections[key]}</span>
                                    <small>{filesUnknown ? '' : summary(context, key, items.length, liveTasks)}</small>
                                </LinkPrimitive>
                                {filesFailed && (
                                    <Button
                                        size="xs"
                                        variant="link-muted"
                                        aria-label="Retry loading files"
                                        onClick={files.retry}
                                    >
                                        Retry
                                    </Button>
                                )}
                                <button
                                    className="HogsTool"
                                    type="button"
                                    aria-expanded={!!expanded[key]}
                                    aria-label={`${expanded[key] ? 'Collapse' : 'Expand'} ${sections[key]}`}
                                    onClick={() => setExpanded({ ...expanded, [key]: !expanded[key] })}
                                >
                                    {expanded[key] ? <IconChevronDown /> : <IconChevronRight />}
                                </button>
                            </div>
                            {expanded[key] && (
                                <div className="HogsOverview__items">
                                    {key === 'mission' && context.topic.mission && (
                                        <Link to={hogUrl(hog, key)} onClick={navigate}>
                                            {context.topic.mission}
                                        </Link>
                                    )}
                                    {items.slice(0, 5).map((row) => (
                                        <Link key={row.id} to={hogUrl(hog, key, row.id)} onClick={navigate}>
                                            {row.label}
                                        </Link>
                                    ))}
                                    <Link to={hogUrl(hog, key)} onClick={navigate}>
                                        Open {sections[key].toLowerCase()}
                                    </Link>
                                </div>
                            )}
                        </div>
                    )
                })}
            </nav>
        </aside>
    )
}
