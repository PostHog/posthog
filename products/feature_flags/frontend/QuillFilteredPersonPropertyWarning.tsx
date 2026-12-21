import { Button, Item, ItemContent, ItemDescription } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { AnyPropertyFilter } from '~/types'

import {
    FILTERED_PERSON_PROPERTY_DOCS_URL,
    FilteredPersonPropertyWarningText,
    filteredPersonUpdateProperties,
} from './FilteredPersonPropertyWarning'

/**
 * Quill surface variant warning when feature flag person conditions rely on
 * ingestion-filtered auto-captured properties that can hold stale values.
 */
export function QuillFilteredPersonPropertyWarning({
    properties,
}: {
    properties: AnyPropertyFilter[] | undefined
}): JSX.Element | null {
    const keys = filteredPersonUpdateProperties(properties)
    if (keys.length === 0) {
        return null
    }

    return (
        <Item
            tone="warning"
            size="sm"
            data-attr="filtered-person-property-warning"
            data-testid="filtered-person-property-warning"
        >
            <ItemContent>
                <ItemDescription>
                    <FilteredPersonPropertyWarningText
                        keys={keys}
                        learnMoreLink={
                            <Button
                                variant="link"
                                size="inline"
                                nativeButton={false}
                                render={<LinkPrimitive to={FILTERED_PERSON_PROPERTY_DOCS_URL} target="_blank" />}
                            >
                                Learn more
                            </Button>
                        }
                    />
                </ItemDescription>
            </ItemContent>
        </Item>
    )
}
