import './DashboardUnavailable.css'

import clsx from 'clsx'
import { type ReactNode, useState } from 'react'

import * as errorHoggie from '@posthog/brand/hoggies/png/error'
import * as rocket from '@posthog/brand/hoggies/png/rocket'
import * as stampDenied from '@posthog/brand/hoggies/png/stamp-denied'
import { Button, Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@posthog/quill'

import { pngHoggie } from 'lib/brand/hoggies'
import { copyToClipboard } from 'lib/utils/copyToClipboard'

import type { LocatedProblem } from '../document/validateDashboard'

const HedgehogDenied = pngHoggie(stampDenied)
const HedgehogError = pngHoggie(errorHoggie)
const HedgehogRocket = pngHoggie(rocket)

export type UnavailableReason = 'notFound' | 'noAccess' | 'invalid' | 'error'

type ProblemView = {
    illustration: ReactNode
    title: ReactNode
    description: ReactNode
}

const DEFAULT_VIEWS: Record<UnavailableReason, ProblemView> = {
    notFound: {
        illustration: <HedgehogRocket />,
        title: 'Dashboard not found',
        description: 'It may have been deleted, or the link is wrong. Check the link or go back to your dashboards.',
    },
    noAccess: {
        illustration: <HedgehogDenied />,
        title: "You don't have access to this dashboard",
        description: 'Ask the dashboard owner or a project admin to give you access.',
    },
    invalid: {
        illustration: <HedgehogError />,
        title: "This dashboard's saved document isn't valid",
        description:
            "Its saved definition has errors, so it can't load. Go back to your dashboards, or open the details to see what to fix.",
    },
    error: {
        illustration: <HedgehogError />,
        title: "This dashboard couldn't be shown",
        description: 'Refresh the page, and if it keeps happening contact support.',
    },
}

export type DashboardUnavailableProps = Partial<ProblemView> & {
    problem: UnavailableReason
    /** Buttons or links for the next step, such as going back to a list. The default view has none. */
    actions?: ReactNode
    problems?: LocatedProblem[]
    className?: string
}

function ProblemDetails({ problems }: { problems: LocatedProblem[] }): JSX.Element {
    const [open, setOpen] = useState(false)
    const count = problems.length === 1 ? '1 problem' : `${problems.length} problems`
    return (
        <div className="DashboardUnavailable__details">
            <Button
                variant="link"
                size="sm"
                aria-expanded={open}
                onClick={() => setOpen(!open)}
                data-attr="dashboard-v2-unavailable-details"
            >
                {open ? `Hide details (${count})` : `Show details (${count})`}
            </Button>
            {open && (
                <div className="DashboardUnavailable__panel">
                    <ul className="DashboardUnavailable__problems">
                        {problems.map((problem, index) => (
                            <li key={index} className="DashboardUnavailable__problem">
                                <span>{problem.message}</span>
                                {(problem.location || problem.path) && (
                                    <span className="DashboardUnavailable__location">
                                        {problem.location}
                                        {problem.location && problem.path && ' · '}
                                        {problem.path && (
                                            <code className="DashboardUnavailable__path">{problem.path}</code>
                                        )}
                                    </span>
                                )}
                            </li>
                        ))}
                    </ul>
                    <Button
                        variant="outline"
                        size="sm"
                        className="DashboardUnavailable__copy"
                        onClick={() => void copyToClipboard(JSON.stringify(problems, null, 2), 'problems')}
                        data-attr="dashboard-v2-unavailable-copy-problems"
                    >
                        Copy problems
                    </Button>
                </div>
            )}
        </div>
    )
}

/**
 * What a host renders in place of `DashboardView` when the dashboard can't load. Each slot replaces the default for
 * that problem, so a product can change only the words, or add its own next step.
 */
export function DashboardUnavailable({
    problem,
    illustration,
    title,
    description,
    actions,
    problems,
    className,
}: DashboardUnavailableProps): JSX.Element {
    const defaults = DEFAULT_VIEWS[problem]
    return (
        <Empty className={clsx('DashboardUnavailable', className)} data-attr={`dashboard-v2-unavailable-${problem}`}>
            <EmptyHeader>
                <EmptyMedia className="DashboardUnavailable__media">{illustration ?? defaults.illustration}</EmptyMedia>
                <EmptyTitle>{title ?? defaults.title}</EmptyTitle>
                <EmptyDescription>{description ?? defaults.description}</EmptyDescription>
            </EmptyHeader>
            {actions && <EmptyContent>{actions}</EmptyContent>}
            {problems && problems.length > 0 && <ProblemDetails problems={problems} />}
        </Empty>
    )
}
