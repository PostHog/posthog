import './hogsWorkspace.scss'
import './hogWork.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import {
    IconArchive,
    IconBell,
    IconChevronRight,
    IconFlag,
    IconFolder,
    IconMessage,
    IconPause,
    IconPlus,
    IconStopFilled,
    IconWarning,
} from '@posthog/icons'
import { Button, Kbd } from '@posthog/quill'

import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
import { stripMarkdown } from 'lib/utils/markdown'
import { urls } from 'scenes/urls'

import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { TodaySidebarBreadcrumb } from '~/layout/today/TodaySidebarBreadcrumb'

import type { HogTaskApi } from './generated/api.schemas'
import { HogConnectionNotice } from './HogConnectionNotice'
import { HogFloat } from './HogFloat'
import { FirstHog, HogForm } from './HogForm'
import { HogList } from './HogList'
import { HogLoadError } from './HogLoadError'
import { HogPortrait } from './HogPortrait'
import { hogUrl, sectionItems } from './hogSections'
import { HogSectionSkeleton } from './HogSectionSkeleton'
import { hogsLogic } from './hogsLogic'
import { heldOutcome, needContext } from './hogWorkState'

function needsRowIcon(task: HogTaskApi | undefined, outcome: string): JSX.Element {
    if (task?.input_question) {
        return <IconMessage />
    }
    if (outcome === 'failed') {
        return <IconWarning />
    }
    if (outcome === 'stopped') {
        return <IconStopFilled />
    }
    return task?.budget_blocked ? <IconPause /> : <IconFlag />
}

export function HogsHome({ project, area }: { project: number; area?: string }): JSX.Element {
    const { hogs, error } = useValues(hogsLogic({ project }))
    const { refresh } = useActions(hogsLogic({ project }))
    const { sidebarBreadcrumbShown } = useValues(todayShellLogic)
    const waiting = Object.values(hogs ?? {})
        .map(({ state: context }) => ({ context, items: sectionItems(context, 'needs') }))
        .filter(({ items }) => items.length > 0)
    const first = !area && hogs && Object.keys(hogs).length === 0
    const failedFirstLoad = !hogs && !!error
    const creating = area === 'new' || first
    const Form = area === 'new' ? HogForm : FirstHog
    return (
        <div className="HogsLanding">
            <header className="HogsHomeBar">
                {sidebarBreadcrumbShown && <TodaySidebarBreadcrumb />}
                <h1>
                    {area === 'new' ? (
                        <IconPlus />
                    ) : area === 'hogs' || first ? (
                        <IconFolder />
                    ) : area === 'archived' ? (
                        <IconArchive />
                    ) : (
                        <IconBell />
                    )}
                    {area === 'new'
                        ? 'New Hog'
                        : area === 'hogs' || first
                          ? 'Your Hogs'
                          : area === 'archived'
                            ? 'Archived Hogs'
                            : 'Needs you'}
                </h1>
                <span className="flex-1" />
                <HogConnectionNotice project={project} />
                {area === 'new' && (
                    <Button
                        size="sm"
                        variant="outline"
                        nativeButton={false}
                        render={<LinkPrimitive to={urls.hogs()} />}
                    >
                        Cancel <Kbd>Esc</Kbd>
                    </Button>
                )}
                {!creating && (
                    <Button
                        size="sm"
                        variant="outline"
                        nativeButton={false}
                        render={<LinkPrimitive to={urls.hogs() + '?area=new'} />}
                    >
                        <IconPlus />
                        New Hog
                    </Button>
                )}
            </header>
            <div className="HogsLanding__body">
                {creating ? (
                    <div className="HogsNew">
                        <Form
                            project={project}
                            onSaved={(id) => {
                                refresh()
                                router.actions.push(hogUrl(id))
                            }}
                        />
                    </div>
                ) : area === 'hogs' || area === 'archived' ? (
                    <div className="HogsSection">
                        <HogList project={project} archived={area === 'archived'} />
                    </div>
                ) : (
                    <div className="HogsAttention">
                        {failedFirstLoad ? (
                            <HogLoadError project={project} />
                        ) : !hogs ? (
                            <HogSectionSkeleton shape="home" label="Loading Hogs" />
                        ) : waiting.length ? (
                            waiting.map(({ context, items }) => (
                                <section className="HogsAttention__group" key={context.topic.id}>
                                    <h2>
                                        <HogPortrait topic={context.topic} size={20} />
                                        <Link to={hogUrl(context.topic.id)}>{context.topic.name}</Link>
                                        <small>{items.length}</small>
                                    </h2>
                                    {items.map((entry) => {
                                        const task = context.tasks.find((t) => t.id === entry.id)
                                        const thread = context.threads.find((t) => t.id === entry.id)
                                        const reason =
                                            typeof thread?.state === 'object' && thread.state?.NeedsYou
                                                ? thread.state.NeedsYou.reason
                                                : undefined
                                        const target = thread?.need
                                            ? hogUrl(context.topic.id, 'chat', `${thread.id}-reply-0`)
                                            : hogUrl(context.topic.id, 'needs', entry.id)
                                        const outcome =
                                            task && task.assignment !== 'Human' && !task.review_before_start
                                                ? heldOutcome(context, task)
                                                : 'waiting'
                                        const detail = thread?.need
                                            ? needContext(context, thread.need)
                                            : (task?.input_question ??
                                              reason ??
                                              task?.result ??
                                              task?.instructions ??
                                              thread?.summary ??
                                              '')
                                        const line = stripMarkdown(detail)
                                        return (
                                            <Link
                                                to={target}
                                                className="HogsNeedsRow"
                                                data-tone={outcome === 'failed' ? 'danger' : undefined}
                                                key={entry.id}
                                            >
                                                <span className="HogsNeedsRow__icon">
                                                    {needsRowIcon(task, outcome)}
                                                </span>
                                                <span className="HogsNeedsRow__text">
                                                    <strong>{entry.label}</strong>
                                                    {line && <small>{line}</small>}
                                                </span>
                                                <span className="HogsNeedsRow__meta">
                                                    <IconChevronRight />
                                                </span>
                                            </Link>
                                        )
                                    })}
                                </section>
                            ))
                        ) : (
                            <div className="HogsQuiet">
                                <HogFloat size={188} />
                                <h2>Nothing needs you</h2>
                                <p>Your Hogs are working on their own.</p>
                            </div>
                        )}
                    </div>
                )}
            </div>
        </div>
    )
}
