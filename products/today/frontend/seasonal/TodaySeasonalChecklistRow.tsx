import { useActions, useValues } from 'kea'

import {
    IconBell,
    IconBug,
    IconCheck,
    IconChevronDown,
    IconExternal,
    IconFlag,
    IconGraph,
    IconLaptop,
    IconMessage,
    IconNotification,
    IconPlug,
    IconPulse,
    IconRocket,
    IconServer,
    IconSparkles,
    IconToggle,
    IconWarning,
} from '@posthog/icons'
import {
    Badge,
    Button,
    Checkbox,
    Item,
    ItemActions,
    ItemContent,
    ItemDescription,
    ItemMedia,
    ItemTitle,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { SeasonalChecklistItemApi, SeasonalItemIconEnumApi } from '../generated/api.schemas'
import { todaySeasonalChecklistLogic } from './todaySeasonalChecklistLogic'
import { TodaySeasonalChoices } from './TodaySeasonalChoices'

const ICONS: Record<SeasonalItemIconEnumApi, typeof IconBell> = {
    bell: IconBell,
    bug: IconBug,
    check: IconCheck,
    flag: IconFlag,
    graph: IconGraph,
    laptop: IconLaptop,
    message: IconMessage,
    notification: IconNotification,
    plug: IconPlug,
    pulse: IconPulse,
    rocket: IconRocket,
    server: IconServer,
    sparkles: IconSparkles,
    toggle: IconToggle,
    warning: IconWarning,
}

function TodaySeasonalActionButton({
    item,
    primary,
    onClick,
}: {
    item: SeasonalChecklistItemApi
    primary: boolean
    onClick: () => void
}): JSX.Element | null {
    const variant = primary ? 'primary' : 'outline'
    if (item.action.kind === 'open_page') {
        if (!item.action.path || !item.action.button_text) {
            return null
        }
        return (
            <Button
                variant={variant}
                render={<LinkPrimitive to={item.action.path} onClickCapture={onClick} />}
                data-attr="today-seasonal-checklist-action"
            >
                {item.action.button_text}
            </Button>
        )
    }
    if (item.action.kind === 'open_url') {
        if (!item.action.url || !item.action.button_text) {
            return null
        }
        return (
            <Button
                variant={variant}
                render={<LinkPrimitive to={item.action.url} target="_blank" onClickCapture={onClick} />}
                data-attr="today-seasonal-checklist-action"
            >
                {item.action.button_text}
                <IconExternal />
            </Button>
        )
    }
    return (
        <Button variant={variant} onClick={onClick} data-attr="today-seasonal-checklist-action">
            <IconSparkles />
            Do it with PostHog AI
        </Button>
    )
}

export function TodaySeasonalChecklistRow({ item }: { item: SeasonalChecklistItemApi }): JSX.Element {
    const { doneKeys, nextItemKey, openChoicesKey } = useValues(todaySeasonalChecklistLogic)
    const { setItemDone, itemActionClicked, toggleChoices } = useActions(todaySeasonalChecklistLogic)
    const done = doneKeys.has(item.key)
    const Icon = item.icon ? ICONS[item.icon] : null
    const withChoices = item.choices.length > 0 && !done
    const choicesOpen = withChoices && openChoicesKey === item.key

    return (
        <Item data-attr="today-seasonal-checklist-item">
            <ItemMedia>
                <Checkbox
                    checked={done}
                    onCheckedChange={(checked: boolean) => setItemDone(item.key, checked, 'checkbox')}
                    disabledReason={item.done ? 'PostHog sees this is already set up.' : null}
                    aria-label={`Mark "${item.title}" as done`}
                    data-attr="today-seasonal-checklist-checkbox"
                />
            </ItemMedia>
            {Icon ? (
                <ItemMedia variant="icon">
                    <Icon />
                </ItemMedia>
            ) : null}
            <ItemContent>
                <ItemTitle className={done ? 'text-muted-foreground' : undefined}>{item.title}</ItemTitle>
                <ItemDescription className="line-clamp-none">{item.description}</ItemDescription>
                {withChoices ? (
                    <Button
                        variant="link-muted"
                        size="sm"
                        className="-ms-2 w-fit"
                        aria-expanded={choicesOpen}
                        onClick={() => toggleChoices(item.key)}
                        data-attr="today-seasonal-checklist-choices-toggle"
                    >
                        {item.choices_title} · {item.choices.length}
                        <IconChevronDown className={choicesOpen ? 'rotate-180' : undefined} />
                    </Button>
                ) : null}
            </ItemContent>
            <ItemActions>
                {done ? (
                    <Badge variant="completed">Done</Badge>
                ) : (
                    <TodaySeasonalActionButton
                        item={item}
                        primary={nextItemKey === item.key}
                        onClick={() => itemActionClicked(item.key)}
                    />
                )}
            </ItemActions>
            {choicesOpen ? <TodaySeasonalChoices item={item} /> : null}
        </Item>
    )
}
