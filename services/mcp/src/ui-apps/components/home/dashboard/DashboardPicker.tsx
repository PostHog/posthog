import {
    Button,
    Heading,
    Select,
    SelectContent,
    SelectGroup,
    SelectGroupLabel,
    SelectItem,
    SelectSeparator,
    SelectTrigger,
} from '@posthog/quill'

import type { HomeDashboardRef } from '../../../apps/home-data'
import { dashboardPickerGroups } from './dashboard-layout'

export function DashboardPicker({
    headingId,
    dashboards,
    current,
    onSwitch,
}: {
    headingId: string
    dashboards: HomeDashboardRef[]
    current: { id: number; name: string }
    onSwitch: (dashboard: HomeDashboardRef) => void
}): JSX.Element {
    const { pinned, recent } = dashboardPickerGroups(dashboards, current)
    const options = [...pinned, ...recent]

    return (
        <Heading size="base" render={<h2 id={headingId} />} className="min-w-0">
            <Select
                value={current.id}
                onValueChange={(value) => {
                    const next = options.find((dashboard) => dashboard.id === value)
                    if (next && next.id !== current.id) {
                        onSwitch(next)
                    }
                }}
            >
                <SelectTrigger
                    aria-label={`Switch dashboard, current: ${current.name}`}
                    render={<Button variant="default" size="sm" className="max-w-full min-w-0 font-semibold" />}
                >
                    <span className="truncate">{current.name}</span>
                </SelectTrigger>
                <SelectContent align="start" alignItemWithTrigger={false} className="max-w-72">
                    {pinned.length ? (
                        <SelectGroup>
                            <SelectGroupLabel>Pinned</SelectGroupLabel>
                            {pinned.map((dashboard) => (
                                <SelectItem key={dashboard.id} value={dashboard.id} className="pe-8">
                                    <span className="min-w-0 truncate">{dashboard.name}</span>
                                </SelectItem>
                            ))}
                        </SelectGroup>
                    ) : null}
                    {pinned.length && recent.length ? <SelectSeparator /> : null}
                    {recent.length ? (
                        <SelectGroup>
                            <SelectGroupLabel>Recent</SelectGroupLabel>
                            {recent.map((dashboard) => (
                                <SelectItem key={dashboard.id} value={dashboard.id} className="pe-8">
                                    <span className="min-w-0 truncate">{dashboard.name}</span>
                                </SelectItem>
                            ))}
                        </SelectGroup>
                    ) : null}
                </SelectContent>
            </Select>
        </Heading>
    )
}
