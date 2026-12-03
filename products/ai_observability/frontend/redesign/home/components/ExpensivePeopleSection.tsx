import { Link } from '@posthog/lemon-ui'

import { PersonDisplay } from 'products/persons/frontend/components/PersonDisplay'

import type { PersonListItemApi } from '../../../generated/api.schemas'
import { formatCostUsd } from '../../shared/formatCost'
import { HomeSection } from './HomeSection'
import { HomeSectionMessage } from './HomeSectionMessage'
import { HomeSectionRetry } from './HomeSectionRetry'
import { HomeSectionSkeleton } from './HomeSectionSkeleton'

export interface ExpensivePeopleSectionProps {
    /** Null while the people load, or after a failed read. */
    people: PersonListItemApi[] | null
    /** True while a read is in flight, so rows of the previous range never show. */
    loading: boolean
    failed: boolean
    needsIdentification: boolean
    docsUrl: string
    onRetry: () => void
    personHref: (person: Pick<PersonListItemApi, 'id'>) => string
    viewAllHref: string
}

const SKELETON_ROWS = 5

function PersonRow({
    person,
    topCost,
    href,
}: {
    person: PersonListItemApi
    topCost: number
    href: string
}): JSX.Element {
    const share = person.cost !== null && topCost > 0 ? (person.cost / topCost) * 100 : 0
    return (
        <Link
            to={href}
            subtle
            className="flex min-w-0 flex-col gap-1 rounded p-1 hover:bg-surface-secondary"
            // pinned: data-attrs feed autocapture; dashboards and tests find the row by this value
            data-attr="home-expensive-person"
        >
            <div className="flex min-w-0 items-center justify-between gap-2">
                <span className="ph-no-capture min-w-0 truncate" title={person.person.label}>
                    <PersonDisplay
                        person={{ distinct_id: person.person.distinctId, properties: {} }}
                        displayName={person.person.label}
                        withIcon="sm"
                        noLink
                        noPopover
                    />
                </span>
                <span className="whitespace-nowrap text-sm tabular-nums" translate="no">
                    {person.cost !== null ? formatCostUsd(person.cost) : '-'}
                </span>
            </div>
            <div className="h-1 rounded bg-surface-secondary">
                {share > 0 ? (
                    <div
                        className="h-1 rounded bg-accent"
                        style={{ width: `${share}%` }}
                        data-attr="home-expensive-person-bar"
                    />
                ) : null}
            </div>
        </Link>
    )
}

function Body({
    people,
    loading,
    failed,
    needsIdentification,
    docsUrl,
    onRetry,
    personHref,
}: ExpensivePeopleSectionProps): JSX.Element {
    if (failed) {
        return (
            <HomeSectionRetry
                text="Could not load the people"
                onRetry={onRetry}
                // pinned: data-attrs feed autocapture; tests find the retry by this value
                data-attr="home-expensive-people-retry"
            />
        )
    }
    if (loading || people === null) {
        return <HomeSectionSkeleton rows={SKELETON_ROWS} rowHeight="h-6" />
    }
    if (needsIdentification) {
        return (
            <HomeSectionMessage>
                <span className="text-base font-semibold text-secondary">Not set up</span>
                <Link
                    to={docsUrl}
                    target="_blank"
                    className="text-xs"
                    // pinned: data-attrs feed autocapture; dashboards and tests find the setup link by this value
                    data-attr="home-expensive-people-not-set-up"
                >
                    Identify your users
                </Link>
            </HomeSectionMessage>
        )
    }
    if (people.length === 0) {
        return <HomeSectionMessage text="No people in this range" />
    }
    const topCost = Math.max(...people.map((person) => person.cost ?? 0))
    return (
        <div className="flex flex-col gap-1">
            {people.map((person) => (
                <PersonRow key={person.id} person={person} topCost={topCost} href={personHref(person)} />
            ))}
        </div>
    )
}

export function ExpensivePeopleSection(props: ExpensivePeopleSectionProps): JSX.Element {
    return (
        <HomeSection
            title="Most expensive users"
            viewAllHref={props.viewAllHref}
            // pinned: data-attrs feed autocapture; dashboards and tests find the link and the section by these values
            viewAllDataAttr="home-expensive-people-view-all"
            data-attr="home-section-expensive-users"
        >
            <Body {...props} />
        </HomeSection>
    )
}
