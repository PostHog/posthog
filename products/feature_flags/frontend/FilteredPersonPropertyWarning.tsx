import React from 'react'

import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { Link } from 'lib/lemon-ui/Link'

import { AnyPropertyFilter, PropertyFilterType } from '~/types'

/**
 * Person properties that ingestion copies from events onto person profiles but omits
 * from standalone DB writes unless a non-filtered property changes or an explicit
 * person event ($identify, $create_alias, $merge_dangerously, $set) runs.
 * Keep in sync with `FILTERED_PERSON_UPDATE_PROPERTIES` in `rust/personhog-leader/src/person_update.rs`.
 */
export const FILTERED_PERSON_UPDATE_PROPERTIES = new Set([
    '$current_url',
    '$pathname',
    '$referring_domain',
    '$referrer',
    '$screen_height',
    '$screen_width',
    '$viewport_height',
    '$viewport_width',
    '$browser',
    '$browser_version',
    '$device_type',
    '$raw_user_agent',
    '$os',
    '$os_name',
    '$os_version',
    '$geoip_postal_code',
    '$geoip_time_zone',
    '$geoip_latitude',
    '$geoip_longitude',
    '$geoip_accuracy_radius',
    '$geoip_subdivision_1_code',
    '$geoip_subdivision_1_name',
    '$geoip_subdivision_2_code',
    '$geoip_subdivision_2_name',
    '$geoip_subdivision_3_code',
    '$geoip_subdivision_3_name',
    '$geoip_city_confidence',
    '$geoip_country_confidence',
    '$geoip_postal_code_confidence',
    '$geoip_subdivision_1_confidence',
    '$geoip_subdivision_2_confidence',
])

export const FILTERED_PERSON_PROPERTY_DOCS_URL = 'https://posthog.com/docs/feature-flags/property-overrides'

/**
 * Returns unique person-property keys referenced by `properties` whose updates are
 * filtered out of standalone person writes during ingestion.
 */
export function filteredPersonUpdateProperties(properties: AnyPropertyFilter[] | undefined): string[] {
    const matched = new Set<string>()
    for (const property of properties ?? []) {
        const isPersonFilter = !property.type || property.type === PropertyFilterType.Person
        if (isPersonFilter && property.key && FILTERED_PERSON_UPDATE_PROPERTIES.has(property.key)) {
            matched.add(property.key)
        }
    }
    return [...matched]
}

/** Shared explanatory text rendered inside both Lemon and Quill filtered-property warnings. */
export function FilteredPersonPropertyWarningText({
    keys,
    learnMoreLink,
}: {
    keys: string[]
    learnMoreLink: React.ReactNode
}): JSX.Element {
    const formattedKeys = keys.map((key) => (
        <code key={key} className="mx-0.5">
            {key}
        </code>
    ))

    return (
        <>
            {keys.length === 1 ? 'Person condition uses ' : 'Person conditions use '}
            {formattedKeys.reduce<React.ReactNode[]>((acc, el, i) => (i === 0 ? [el] : [...acc, ', ', el]), [])}, which
            ingestion does not persist to the person profile on its own unless another person property changes or an
            explicit person event (<code>$identify</code>, <code>$set</code>) runs. Flags using{' '}
            {keys.length === 1 ? 'it' : 'them'} can evaluate against stale stored values unless the SDK sends current
            person properties with flag requests (e.g.{' '}
            <code>setAllPersonProfilePropertiesAsPersonPropertiesForFlags</code> in <code>posthog-js</code>).{' '}
            {learnMoreLink}
        </>
    )
}

/**
 * Warns when feature flag person conditions rely on auto-captured properties that
 * may hold stale stored values on the person profile.
 */
export function FilteredPersonPropertyWarning({
    properties,
    className,
}: {
    properties: AnyPropertyFilter[] | undefined
    className?: string
}): JSX.Element | null {
    const keys = filteredPersonUpdateProperties(properties)
    if (keys.length === 0) {
        return null
    }

    return (
        <LemonBanner type="warning" className={className}>
            <span data-attr="filtered-person-property-warning" data-testid="filtered-person-property-warning">
                <FilteredPersonPropertyWarningText
                    keys={keys}
                    learnMoreLink={
                        <Link to={FILTERED_PERSON_PROPERTY_DOCS_URL} target="_blank">
                            Learn more
                        </Link>
                    }
                />
            </span>
        </LemonBanner>
    )
}
