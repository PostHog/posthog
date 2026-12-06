import {
    Button,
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
import type { HomeDashboardInfo } from './useHomeDashboard'

export function DashboardPicker({
    dashboards,
    current,
    onSwitch,
}: {
    dashboards: HomeDashboardRef[]
    current: HomeDashboardInfo
    onSwitch: (dashboard: HomeDashboardRef) => void
}): JSX.Element | null {
    const { pinned, recent } = dashboardPickerGroups(dashboards, current)
    const options = [...pinned, ...recent]
    if (options.length < 2) {
        return null
    }

    return (
        <Select
            value={current.id}
            onValueChange={(value) => {
                const next = options.find((dashboard) => dashboard.id === value)
                if (next && next.id !== current.id) {
                    onSwitch(next)
                }
            }}
        >
            <SelectTrigger aria-label="Switch dashboard" render={<Button variant="default" size="icon-sm" />} />
            <SelectContent align="start" alignItemWithTrigger={false} className="max-w-72">
                {pinned.length ? (
                    <SelectGroup>
                        <SelectGroupLabel>Pinned</SelectGroupLabel>
                        {pinned.map((dashboard) => (
                            <SelectItem key={dashboard.id} value={dashboard.id} className="pe-8">
                                <span className="truncate">{dashboard.name}</span>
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
                                <span className="truncate">{dashboard.name}</span>
                            </SelectItem>
                        ))}
                    </SelectGroup>
                ) : null}
            </SelectContent>
        </Select>
    )
}
