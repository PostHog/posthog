import { dayjs } from 'lib/dayjs'
import { urls } from 'scenes/urls'

import type { TodayPulseBrief } from './todayForYouSources'
import { TodayRow } from './TodayRow'
import { PULSE_BRIEF_ICON } from './todayRowIcons'

export function TodayPulseBriefRow({ pulseBrief }: { pulseBrief: TodayPulseBrief }): JSX.Element {
    const { brief, configName } = pulseBrief
    return (
        <TodayRow
            tone="neutral"
            icon={PULSE_BRIEF_ICON}
            title={configName ?? 'Product brief'}
            label="Pulse"
            facts={[`Ready ${dayjs(brief.updated_at ?? brief.created_at).fromNow()}`]}
            to={urls.pulse()}
            dataAttr="today-pulse-brief-row"
        />
    )
}
