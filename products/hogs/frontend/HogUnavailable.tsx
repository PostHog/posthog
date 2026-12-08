import './hogsWorkspace.scss'
import './hogWork.scss'

import { useValues } from 'kea'

import { IconChevronRight, IconFolder, IconPlus } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { TodaySidebarBreadcrumb } from '~/layout/today/TodaySidebarBreadcrumb'

import { HogFloat } from './HogFloat'
import { HogPortrait } from './HogPortrait'
import { hogUrl } from './hogSections'
import { hogsLogic } from './hogsLogic'

const RECENT_LIMIT = 3

export function HogUnavailable({ project }: { project: number }): JSX.Element {
    const { hogs, sortedHogIds } = useValues(hogsLogic({ project }))
    const { phoneLayout, sidebarVisible, sidebarBreadcrumbShown } = useValues(todayShellLogic)
    const sidebarHidden = phoneLayout || !sidebarVisible
    const present = sortedHogIds.flatMap((id) => (hogs?.[id] ? [hogs[id].state.topic] : []))
    const recent = present.slice(0, RECENT_LIMIT)
    const listShown = sidebarHidden && recent.length > 0
    const allHogsButtonShown = !listShown && present.length > 0
    return (
        <div className="HogsLanding">
            {sidebarBreadcrumbShown && (
                <header className="HogsHomeBar">
                    <TodaySidebarBreadcrumb />
                </header>
            )}
            <section className="HogsUnavailable" aria-labelledby="hogs-unavailable-title">
                <HogFloat size={88} />
                <h2 id="hogs-unavailable-title" className="HogsUnavailable__title">
                    Could not open this Hog
                </h2>
                <p className="HogsUnavailable__text">It was deleted, or it belongs to another project.</p>
                {listShown && (
                    <nav className="HogsUnavailable__recent" aria-labelledby="hogs-unavailable-recent">
                        <h3 id="hogs-unavailable-recent" className="HogsUnavailable__caption">
                            Recent Hogs
                        </h3>
                        {recent.map((topic) => (
                            <Link
                                key={topic.id}
                                to={hogUrl(topic.id)}
                                className="HogsUnavailable__hog"
                                data-attr="hogs-unavailable-open"
                            >
                                <HogPortrait topic={topic} size={24} />
                                <span className="HogsUnavailable__name">{topic.name}</span>
                                <IconChevronRight className="HogsUnavailable__chevron" />
                            </Link>
                        ))}
                        <Link
                            to={urls.hogs() + '?area=hogs'}
                            className="HogsUnavailable__hog HogsUnavailable__all"
                            data-attr="hogs-unavailable-list"
                        >
                            <IconFolder className="HogsUnavailable__icon" />
                            <span className="HogsUnavailable__name">All Hogs</span>
                            <span className="HogsUnavailable__count">{present.length}</span>
                            <IconChevronRight className="HogsUnavailable__chevron" />
                        </Link>
                    </nav>
                )}
                <div className="HogsUnavailable__actions">
                    {allHogsButtonShown && (
                        <Button
                            variant="outline"
                            nativeButton={false}
                            data-attr="hogs-unavailable-list"
                            render={<LinkPrimitive to={urls.hogs() + '?area=hogs'} />}
                        >
                            All Hogs
                        </Button>
                    )}
                    <Button
                        variant="outline"
                        nativeButton={false}
                        data-attr="hogs-unavailable-new"
                        render={<LinkPrimitive to={urls.hogs() + '?area=new'} />}
                    >
                        <IconPlus />
                        New Hog
                    </Button>
                </div>
            </section>
        </div>
    )
}
