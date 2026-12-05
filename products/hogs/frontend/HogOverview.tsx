import './hogsWorkspace.scss'

import { useActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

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

import type { HogTopicStateApi } from './generated/api.schemas'
import { HogBudgetLine } from './HogBudgetLine'
import { hogFilesLogic } from './hogFilesLogic'
import { goalInvestigation, worseFirst } from './hogGoalTrend'
import { HogGoalTrendChip } from './HogGoalTrendChip'
import { hogLogic } from './hogLogic'
import { HogSection, hogUrl, sectionItems, sectionKeys, sections } from './hogSections'
import { reportThreads, visibleTask } from './hogWorkState'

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

function activity(context: HogTopicStateApi, section: keyof typeof sections, liveTasks: ReadonlySet<string>): string {
    if (section === 'tasks') {
        const running = context.tasks.filter((t) => visibleTask(t) && liveTasks.has(t.id)).length
        return running ? `${running} running` : ''
    }
    if (section === 'inbox') {
        const unread = reportThreads(context).filter((t) => t.unseen).length
        return unread ? `${unread} new` : ''
    }
    return ''
}

export function HogOverview({
    project,
    context,
    section,
    dismiss,
    navigate,
}: {
    project: number
    context: HogTopicStateApi
    section: HogSection
    dismiss: () => void
    navigate: () => void
}): JSX.Element {
    const [expanded, setExpanded] = useState<Partial<Record<keyof typeof sections, boolean>>>({})
    const hog = context.topic.id
    const filesLogic = hogFilesLogic({ project, hog })
    const { entries: files, warning: filesWarning, error: filesError } = useValues(filesLogic)
    const { requestHogFiles, retryHogFiles } = useActions(filesLogic)
    useEffect(() => {
        requestHogFiles()
    }, [requestHogFiles])
    const { liveTasks } = useValues(hogLogic({ project, hog }))
    return (
        <aside className="HogsOverview" aria-label="Hog overview">
            <header>
                <h2>Overview</h2>
                <button type="button" className="HogsTool" onClick={dismiss} aria-label="Hide overview">
                    <IconSidePanel />
                </button>
            </header>
            <nav aria-label="Hog sections">
                {sectionKeys.map((key) => {
                    const Icon = icons[key]
                    const items =
                        key === 'files'
                            ? (files ?? []).map(({ path }) => ({ id: path, label: path }))
                            : sectionItems(context, key)
                    const filesUnknown = key === 'files' && (!files || !!filesWarning)
                    const filesFailed = key === 'files' && (!!filesError || !!filesWarning)
                    const missionLink = key === 'mission' && !!context.topic.mission
                    const busyLabel = activity(context, key, liveTasks)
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
                                    <small>
                                        {busyLabel && (
                                            <span
                                                className="HogsOverview__activity"
                                                role="img"
                                                aria-label={busyLabel}
                                                title={busyLabel}
                                            />
                                        )}
                                        {filesUnknown ? '' : items.length}
                                    </small>
                                </LinkPrimitive>
                                {filesFailed && (
                                    <Button
                                        size="xs"
                                        variant="link-muted"
                                        aria-label="Retry loading files"
                                        onClick={retryHogFiles}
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
                                    {missionLink && (
                                        <Link to={hogUrl(hog, key)} onClick={navigate}>
                                            {context.topic.mission}
                                        </Link>
                                    )}
                                    {key === 'mission'
                                        ? worseFirst(context.topic.goals)
                                              .slice(0, 5)
                                              .map((goal) => {
                                                  const investigation =
                                                      goal.trend?.direction === 'worse'
                                                          ? goalInvestigation(context, goal.id)
                                                          : null
                                                  return (
                                                      <span key={goal.id} className="HogsOverview__goal">
                                                          <Link
                                                              to={
                                                                  investigation
                                                                      ? hogUrl(hog, 'tasks', investigation.id)
                                                                      : hogUrl(hog, key, goal.id)
                                                              }
                                                              onClick={navigate}
                                                          >
                                                              {goal.text}
                                                          </Link>
                                                          <HogGoalTrendChip
                                                              goal={goal}
                                                              hog={hog}
                                                              investigation={investigation}
                                                          />
                                                      </span>
                                                  )
                                              })
                                        : items.slice(0, 5).map((row) => (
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
            <HogBudgetLine project={project} hog={hog} />
        </aside>
    )
}
