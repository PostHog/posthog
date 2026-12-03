import { Link } from 'lib/lemon-ui/Link'

// Matches a Slack-style `<url|label>` (label optional) or a bare URL. A bare URL stops before trailing
// sentence punctuation so a URL ending a sentence keeps a clean href.
const DESCRIPTION_LINK_REGEX = /<(https?:\/\/[^|>\s]+)(?:\|([^>]*))?>|(https?:\/\/[^\s<]*[^\s<.,;:!?)\]}'"])/g

export function linkifyCustomerTaskDescription(description: string): (string | JSX.Element)[] {
    const parts: (string | JSX.Element)[] = []
    let lastIndex = 0
    for (const match of description.matchAll(DESCRIPTION_LINK_REGEX)) {
        const [raw, slackUrl, slackLabel, bareUrl] = match
        const url = slackUrl ?? bareUrl
        if (match.index > lastIndex) {
            parts.push(description.slice(lastIndex, match.index))
        }
        parts.push(
            <Link key={match.index} to={url} target="_blank" subtle>
                {slackLabel || url}
            </Link>
        )
        lastIndex = match.index + raw.length
    }
    if (lastIndex < description.length) {
        parts.push(description.slice(lastIndex))
    }
    return parts
}
