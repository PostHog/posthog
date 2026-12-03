import { Button, Item, ItemContent, ItemDescription } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { Noun } from '~/models/groupsModel'

/** Quill version of `MissingPersonsAlert`: why the count is higher than the listed actors. */
export function QuillMissingPersonsAlert({
    actorLabel,
    missingActorsCount,
}: {
    actorLabel: Noun
    missingActorsCount: number
}): JSX.Element {
    return (
        <Item tone="info" size="sm">
            <ItemContent>
                <ItemDescription>
                    <span translate="no">{missingActorsCount}</span>{' '}
                    <span>{missingActorsCount > 1 ? `${actorLabel.plural} are` : `${actorLabel.singular} is`}</span> not
                    shown because they've been merged with those listed, or deleted.{' '}
                    <Button
                        variant="link"
                        size="inline"
                        nativeButton={false}
                        render={
                            <LinkPrimitive
                                to="https://posthog.com/docs/how-posthog-works/queries#insights-counting-unique-persons"
                                target="_blank"
                            />
                        }
                    >
                        Learn more.
                    </Button>
                </ItemDescription>
            </ItemContent>
        </Item>
    )
}
