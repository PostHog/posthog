// Properties automatically mapped from events to persons
const EVENT_TO_PERSON_PROPERTIES = new Set([
    // mobile params
    '$app_build',
    '$app_name',
    '$app_namespace',
    '$app_version',
    // web params
    '$browser',
    '$browser_version',
    '$device_type',
    '$current_url',
    '$pathname',
    '$os',
    '$os_name', // $os_name is a special case, it's treated as an alias of $os!
    '$os_version',
    '$referring_domain',
    '$referrer',
    '$screen_height',
    '$screen_width',
    '$viewport_height',
    '$viewport_width',
    '$raw_user_agent',
])

// UTM and campaign tracking properties
// Keep in sync with:
// - taxonomy.tsx (CAMPAIGN_PROPERTIES)
// - posthog-js event-utils.ts (CAMPAIGN_PARAMS)
const CAMPAIGN_PROPERTIES = new Set([
    'utm_source',
    'utm_medium',
    'utm_campaign',
    'utm_content',
    'utm_name',
    'utm_term',
    'gclid', // google ads
    'gad_source', // google ads
    'gclsrc', // google ads 360
    'dclid', // google display ads
    'gbraid', // google ads, web to app
    'wbraid', // google ads, app to web
    'fbclid', // facebook
    'msclkid', // microsoft
    'twclid', // twitter
    'li_fat_id', // linkedin
    'mc_cid', // mailchimp campaign id
    'igshid', // instagram
    'ttclid', // tiktok
    'rdt_cid', // reddit
    'irclid', // impact
    '_kx', // klaviyo
    // Additional campaign params specific to person properties
    'epik',
    'qclid',
    'sccid',
    'oppref', // openai ads
    'bfcid', // freebuff
])

export const eventToPersonProperties = new Set([...EVENT_TO_PERSON_PROPERTIES, ...CAMPAIGN_PROPERTIES])

export const initialCampaignParams = new Set(
    Array.from(CAMPAIGN_PROPERTIES, (key) => `$initial_${key.replace('$', '')}`)
)

/**
 * Properties that should NOT trigger a person update on their own.
 * These change frequently but aren't valuable enough to update the person record for.
 * They will still be included in the person properties when an update happens for other reasons.
 *
 * This is the single source of truth for person update filtering logic.
 *
 * Note: Properties NOT in this list will trigger updates by default.
 *
 * GeoIP properties source: posthog/geoip.py and posthog/taxonomy/taxonomy.py
 * GeoIP properties that DO trigger updates (not listed here): $geoip_country_name, $geoip_city_name
 */
export const FILTERED_PERSON_UPDATE_PROPERTIES = new Set([
    // URL/navigation properties - change on every page view
    '$current_url',
    '$pathname',
    '$referring_domain',
    '$referrer',

    // Screen/viewport dimensions - can change on window resize
    '$screen_height',
    '$screen_width',
    '$viewport_height',
    '$viewport_width',

    // Browser/device properties - change less frequently but still filtered
    '$browser',
    '$browser_version',
    '$device_type',
    '$raw_user_agent',
    '$os',
    '$os_name',
    '$os_version',

    // GeoIP properties - filtered because they change frequently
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

/**
 * Determines if a property key should be filtered out from triggering person updates.
 * These are properties that change frequently but aren't valuable enough to update the person record for.
 */
export function isFilteredPersonUpdateProperty(key: string): boolean {
    return FILTERED_PERSON_UPDATE_PROPERTIES.has(key)
}
