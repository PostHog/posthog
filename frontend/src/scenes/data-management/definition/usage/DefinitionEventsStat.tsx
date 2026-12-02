import { useValues } from 'kea'

import { definitionEventVolumeLogic } from './definitionEventVolumeLogic'
import { DefinitionHeaderStat } from './DefinitionHeaderStat'
import { EventVolume, percentChange } from './eventVolume'
import { formatQueryUsageChange } from './queryUsageSummary'

function personsLine(volume: EventVolume): string {
    const count = volume.uniquePersons.toLocaleString()
    const persons = `${count} unique ${volume.uniquePersons === 1 ? 'person' : 'persons'}`
    const change = percentChange(volume.uniquePersons, volume.previousUniquePersons)
    return change === null ? persons : `${persons} · ${formatQueryUsageChange(change)}`
}

export function DefinitionEventsStat({ eventName }: { eventName: string }): JSX.Element {
    const { eventVolume, eventVolumeLoading } = useValues(definitionEventVolumeLogic({ eventName }))

    return (
        <DefinitionHeaderStat
            title="Events · 30 days"
            tooltip="Events captured in the last 30 days in the project's timezone, including today, compared with the 30 days before."
            dataAttr="definition-events-stat"
            loading={eventVolumeLoading}
            failedMessage="Couldn't load the event count. Refresh the page to try again."
            value={eventVolume?.total ?? null}
            change={eventVolume ? percentChange(eventVolume.total, eventVolume.previousTotal) : null}
            daily={eventVolume ? { labels: eventVolume.days, data: eventVolume.events } : null}
            subtitle={eventVolume ? personsLine(eventVolume) : null}
        />
    )
}
