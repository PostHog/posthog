import { useValues } from 'kea'

import {
    Autocomplete,
    AutocompleteContent,
    AutocompleteInput,
    AutocompleteItem,
    AutocompleteList,
    AutocompleteTrigger,
    InputGroupButton,
} from '@posthog/quill'

import { pluralize } from 'lib/utils/strings'

import { aiVisibilityTopicsLogic } from './aiVisibilityTopicsLogic'
import { sameTopic } from './utils'

/** A topic field that lists the project's topics on click, so picking one is the default and typing adds a new one. */
export const AiVisibilityTopicInput = ({
    id,
    value,
    onChange,
    maxLength,
    placeholder,
    autoFocus,
    dataAttr,
}: {
    id: string
    value: string
    onChange: (topic: string) => void
    maxLength: number
    placeholder?: string
    autoFocus?: boolean
    dataAttr: string
}): JSX.Element => {
    const { namedTopics } = useValues(aiVisibilityTopicsLogic)
    const typed = value.trim()
    const isNew = typed !== '' && !namedTopics.some(({ topic }) => sameTopic(topic, typed))
    // A field that already holds a topic (when editing, or after a pick) lists every topic, so another one is a click
    // away. The list narrows only once the text stops naming a topic.
    const namesTopic = typed !== '' && !isNew
    const topics = namedTopics.map(({ topic }) => topic)
    // The highlight stays at its index when the list widens, so the named topic goes first to keep it highlighted.
    // Otherwise Enter would swap it for whichever topic comes first.
    const items = namesTopic
        ? [...topics.filter((topic) => sameTopic(topic, typed)), ...topics.filter((topic) => !sameTopic(topic, typed))]
        : [...topics, ...(isNew ? [typed] : [])]
    const promptCounts = new Map(namedTopics.map(({ topic, prompts }) => [topic, prompts]))

    return (
        <Autocomplete
            items={items}
            value={value}
            onValueChange={(next: string) => onChange(next)}
            filter={namesTopic ? null : undefined}
            openOnInputClick
        >
            <AutocompleteInput
                id={id}
                showSearchIcon={false}
                maxLength={maxLength}
                placeholder={placeholder}
                autoFocus={autoFocus}
                data-attr={dataAttr}
            >
                <AutocompleteTrigger aria-label="Show topics" render={<InputGroupButton size="icon-xs" />} />
            </AutocompleteInput>
            <AutocompleteContent>
                <AutocompleteList>
                    {(topic: string) => (
                        <AutocompleteItem key={topic} value={topic}>
                            {promptCounts.has(topic) ? (
                                <span className="flex w-full justify-between gap-4">
                                    <span>{topic}</span>
                                    <span className="text-muted-foreground">
                                        {pluralize(promptCounts.get(topic) ?? 0, 'prompt')}
                                    </span>
                                </span>
                            ) : (
                                `Create "${topic}"`
                            )}
                        </AutocompleteItem>
                    )}
                </AutocompleteList>
            </AutocompleteContent>
        </Autocomplete>
    )
}
