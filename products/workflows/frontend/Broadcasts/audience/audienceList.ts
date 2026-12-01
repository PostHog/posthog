import { AnyPersonScopeFilter, AnyPropertyFilter, PropertyFilterType, PropertyOperator } from '~/types'

import type { CohortApi } from 'products/cohorts/frontend/generated/api.schemas'

import type { PeopleImportApi } from '../../generated/api.schemas'
import type { AudienceCohort } from './broadcastAudienceCohortsLogic'

export async function readCsvText(file: File): Promise<string> {
    const bytes = await file.arrayBuffer()
    try {
        return new TextDecoder('utf-8', { fatal: true }).decode(bytes)
    } catch {
        throw new Error('This file isn\'t saved as UTF-8. Save it as "CSV UTF-8" and upload it again.')
    }
}

export function defaultListCohortName(broadcastName: string, date: string): string {
    const name = broadcastName.trim()
    return `${name && name !== 'New broadcast' ? `${name} recipients` : 'Broadcast recipients'}, ${date}`
}

type MaybeNegatedFilter = AnyPropertyFilter & { negation?: boolean }

function isCohortExclusion(filter: AnyPropertyFilter): boolean {
    return (
        filter.type === PropertyFilterType.Cohort &&
        ((filter as MaybeNegatedFilter).negation === true || filter.operator === PropertyOperator.NotIn)
    )
}

export function isCohortInclusion(filter: AnyPropertyFilter): boolean {
    return filter.type === PropertyFilterType.Cohort && !isCohortExclusion(filter)
}

export function withCohortExclusionOperator(filter: AnyPropertyFilter): AnyPropertyFilter {
    if (!isCohortExclusion(filter)) {
        return filter
    }
    const { negation: _negation, ...rest } = filter as MaybeNegatedFilter
    return { ...rest, operator: PropertyOperator.NotIn } as AnyPropertyFilter
}

export const COMPUTED_FILTER_KEYS = new Set(['bytecode', 'bytecode_error', 'conditionHash'])

export function toActorsQueryProperties(audienceProperties: AnyPropertyFilter[]): AnyPersonScopeFilter[] {
    return audienceProperties.map((filter) => {
        const { negation: _negation, ...rest } = withCohortExclusionOperator(filter) as MaybeNegatedFilter
        return Object.fromEntries(
            Object.entries(rest).filter(([key]) => !COMPUTED_FILTER_KEYS.has(key))
        ) as AnyPersonScopeFilter
    })
}

export function audienceCohortIds(audienceProperties: AnyPropertyFilter[]): number[] {
    return [
        ...new Set(
            audienceProperties
                .filter((filter) => filter.type === PropertyFilterType.Cohort)
                .map((filter) => Number(filter.value))
                .filter((id) => Number.isFinite(id))
        ),
    ]
}

export function toAudienceCohort(id: number, cohort: CohortApi): AudienceCohort {
    return {
        id,
        name: cohort.name ?? `Cohort ${id}`,
        isStatic: !!cohort.is_static,
        isCalculating: !!cohort.is_calculating,
        calculatedBefore: !!cohort.last_calculation,
        failed: (cohort.errors_calculating ?? 0) > 0 && !cohort.is_calculating,
        count: cohort.count ?? null,
        importTotal: cohort.last_import_total_count ?? null,
        importUnmatched: cohort.last_import_unmatched_count ?? null,
    }
}

export function audienceCohortLaunchError(cohort: AudienceCohort): string | null {
    if (!cohort.isStatic) {
        return cohort.isCalculating && !cohort.calculatedBefore
            ? `"${cohort.name}" is still calculating who's in it. You can launch when it finishes.`
            : null
    }
    if (cohort.isCalculating) {
        return `"${cohort.name}" is still matching people. You can launch when it finishes.`
    }
    if (cohort.failed) {
        return `"${cohort.name}" couldn't match its people. Remove it from the recipients, or upload the list again.`
    }
    return null
}

export interface AudienceCohortLaunchError {
    cohortId: number
    message: string
}

export function blockingCohortLaunchErrors(
    errors: AudienceCohortLaunchError[],
    realtimeCohortId: number | null | undefined
): string[] {
    return errors.filter((error) => error.cohortId !== realtimeCohortId).map((error) => error.message)
}

export function peopleImportMessage(cohortName: string, summary: PeopleImportApi): string {
    const parts = [`Added "${cohortName}" to the audience.`]
    if (summary.new_people) {
        parts.push(`${summary.new_people} new ${summary.new_people === 1 ? 'person was' : 'people were'} created.`)
    }
    const skipped: [number, string][] = [
        [summary.dropped_invalid_email, 'had no valid email'],
        [summary.dropped_duplicate_email, 'repeated an email or distinct ID'],
        [summary.dropped_too_large, 'held more than 4KB of data'],
    ]
    const reasons = skipped.filter(([count]) => count > 0).map(([count, reason]) => `${count} ${reason}`)
    const skippedRows = skipped.reduce((total, [count]) => total + count, 0)
    if (skippedRows) {
        parts.push(`Skipped ${skippedRows} ${skippedRows === 1 ? 'row' : 'rows'}: ${reasons.join(', ')}.`)
    }
    parts.push('Their properties can take a minute to update.')
    return parts.join(' ')
}
