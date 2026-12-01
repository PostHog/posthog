import { useActions } from 'kea'

import { IconCheck } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { SeasonalChecklistItemApi } from '../generated/api.schemas'
import { todaySeasonalChecklistLogic } from './todaySeasonalChecklistLogic'

export function TodaySeasonalChoices({ item }: { item: SeasonalChecklistItemApi }): JSX.Element {
    const { choiceClicked } = useActions(todaySeasonalChecklistLogic)
    return (
        <ul className="mt-2 flex flex-col gap-1" data-attr="today-seasonal-checklist-choices">
            {item.choices.map((choice, position) => (
                <li key={choice.key} className="flex items-center gap-2">
                    <span className="min-w-0 truncate font-medium">{choice.title}</span>
                    <span className="text-muted-foreground shrink-0 text-xs">{choice.detail}</span>
                    <span className="ml-auto shrink-0">
                        {choice.done ? (
                            <span className="text-muted-foreground flex items-center gap-1 text-xs">
                                <IconCheck />
                                {choice.button_text}
                            </span>
                        ) : (
                            <Button
                                variant="outline"
                                size="sm"
                                render={
                                    <LinkPrimitive
                                        to={choice.path}
                                        onClickCapture={() => choiceClicked(item.key, choice.key, position)}
                                    />
                                }
                                data-attr="today-seasonal-checklist-choice"
                            >
                                {choice.button_text}
                            </Button>
                        )}
                    </span>
                </li>
            ))}
        </ul>
    )
}
