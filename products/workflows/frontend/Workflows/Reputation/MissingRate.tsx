import { Tooltip } from '@posthog/lemon-ui'

// AWS returning nothing for a metric is not the same as the metric being zero, and a 0.00% spam
// complaint rate with a green tag is the most misleading thing this table could show. The API names
// the rates it could not load, and those say so instead.
export function MissingRate({ reason }: { reason: 'unavailable' | 'no-rate' }): JSX.Element {
    const tooltip =
        reason === 'unavailable'
            ? 'AWS did not return this metric, so there is no number to show. It usually reappears on the next refresh.'
            : 'No complaints could be measured here: either this provider does not report them back to senders, or none of your email to it was delivered. Watch the delivery rate instead.'
    return (
        <Tooltip title={tooltip}>
            <span className="text-secondary cursor-default">
                {reason === 'unavailable' ? "Couldn't load" : 'No data'}
            </span>
        </Tooltip>
    )
}
