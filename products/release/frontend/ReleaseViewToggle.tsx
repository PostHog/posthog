import { router } from 'kea-router'

import { IconCalendar, IconList } from '@posthog/icons'
import { ToggleGroup, ToggleGroupItem } from '@posthog/quill'

import { urls } from 'scenes/urls'

type ReleaseView = 'list' | 'calendar'

const VIEWS: { value: ReleaseView; label: string; icon: JSX.Element; to: () => string }[] = [
    { value: 'calendar', label: 'Calendar', icon: <IconCalendar />, to: urls.releaseCalendar },
    { value: 'list', label: 'List', icon: <IconList />, to: urls.releaseList },
]

export function ReleaseViewToggle({ view }: { view: ReleaseView }): JSX.Element {
    return (
        <ToggleGroup
            value={[view]}
            onValueChange={(next) => {
                const target = VIEWS.find((item) => item.value === next[0])
                if (target && target.value !== view) {
                    router.actions.push(target.to())
                }
            }}
            aria-label="Release view"
        >
            {VIEWS.map((item) => (
                <ToggleGroupItem key={item.value} value={item.value} size="sm" data-attr={`release-view-${item.value}`}>
                    {item.icon}
                    {item.label}
                </ToggleGroupItem>
            ))}
        </ToggleGroup>
    )
}
