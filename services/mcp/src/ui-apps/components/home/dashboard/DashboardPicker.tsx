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

// SelectItem wraps its children in a text element whose minimum width is the whole name, so a long name overflows the
// popup instead of truncating unless that wrapper may shrink.
const OPTION_CLASS_NAME = 'pe-8 *:min-w-0'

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

    if (options.length < 2) {
        return (
            <Heading size="base" render={<h2 id={headingId} />} className="min-w-0 wrap-break-word">
                {current.name}
            </Heading>
        )
    }

    return (
        <>
            <Heading size="base" render={<h2 id={headingId} />} className="sr-only">
                {current.name}
            </Heading>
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
                    aria-label="Switch dashboard"
                    render={<Button variant="default" size="sm" className="max-w-full min-w-0 font-semibold" />}
                >
                    <span className="truncate">{current.name}</span>
                </SelectTrigger>
                <SelectContent align="start" alignItemWithTrigger={false} className="max-w-72">
                    {pinned.length ? (
                        <SelectGroup>
                            <SelectGroupLabel>Pinned</SelectGroupLabel>
                            {pinned.map((dashboard) => (
                                <SelectItem key={dashboard.id} value={dashboard.id} className={OPTION_CLASS_NAME}>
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
                                <SelectItem key={dashboard.id} value={dashboard.id} className={OPTION_CLASS_NAME}>
                                    <span className="min-w-0 truncate">{dashboard.name}</span>
                                </SelectItem>
                            ))}
                        </SelectGroup>
                    ) : null}
                </SelectContent>
            </Select>
        </>
    )
}
