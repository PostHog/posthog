import { DateTime } from 'luxon'

import { CyclotronPerson } from '~/cdp/types'

const GEOIP_TIMEZONE_PROPERTY = '$geoip_time_zone'

export interface TimezoneConfig {
    timezone?: string | null
    use_person_timezone?: boolean
    fallback_timezone?: string | null
}

function isValidTimezone(timezone: string): boolean {
    return DateTime.utc().setZone(timezone).isValid
}

export function resolveTimezone(config: TimezoneConfig, person?: CyclotronPerson): string {
    const fallback = config.fallback_timezone || config.timezone || 'UTC'

    if (config.use_person_timezone) {
        if (person?.properties) {
            const personTimezone = person.properties[GEOIP_TIMEZONE_PROPERTY]
            if (personTimezone && typeof personTimezone === 'string' && isValidTimezone(personTimezone)) {
                return personTimezone
            }
        }
        return fallback
    }
    return config.timezone || 'UTC'
}
