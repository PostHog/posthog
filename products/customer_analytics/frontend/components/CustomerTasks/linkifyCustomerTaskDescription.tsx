import { Link } from 'lib/lemon-ui/Link'

// Matches a Slack-style `<url|label>` (label optional) or a bare URL. Neither Slack capture may cross another `<`,
// so a run of unclosed `<https://…|` openers is scanned once instead of once per opener.
const DESCRIPTION_LINK_REGEX = /<(https?:\/\/[^<|>\s]+)(?:\|([^<>]*))?>|(https?:\/\/[^\s<]+)/g

const TRAILING_PUNCTUATION = new Set(['.', ',', ';', ':', '!', '?', "'", '"'])
const CLOSER_FOR_OPENER: Record<string, string> = { '(': ')', '[': ']', '{': '}' }
const CLOSERS = new Set(Object.values(CLOSER_FOR_OPENER))

// Drops trailing sentence punctuation and unmatched closing brackets, so a URL ending a sentence or sitting inside
// parentheses keeps a clean href while `…/Function_(mathematics)` keeps its own closing parenthesis.
function trimBareUrl(url: string): string {
    const unmatchedClosers: Record<string, number> = {}
    for (const char of url) {
        if (CLOSERS.has(char)) {
            unmatchedClosers[char] = (unmatchedClosers[char] ?? 0) + 1
        } else if (char in CLOSER_FOR_OPENER) {
            const closer = CLOSER_FOR_OPENER[char]
            unmatchedClosers[closer] = (unmatchedClosers[closer] ?? 0) - 1
        }
    }
    let end = url.length
    while (end > 0) {
        const last = url[end - 1]
        if (TRAILING_PUNCTUATION.has(last)) {
            end--
        } else if (CLOSERS.has(last) && unmatchedClosers[last] > 0) {
            unmatchedClosers[last]--
            end--
        } else {
            break
        }
    }
    return url.slice(0, end)
}

export function linkifyCustomerTaskDescription(description: string): (string | JSX.Element)[] {
    const parts: (string | JSX.Element)[] = []
    let lastIndex = 0
    for (const match of description.matchAll(DESCRIPTION_LINK_REGEX)) {
        const [raw, slackUrl, slackLabel, bareUrl] = match
        const url = slackUrl ?? trimBareUrl(bareUrl)
        if (!/^https?:\/\/./.test(url)) {
            continue
        }
        if (match.index > lastIndex) {
            parts.push(description.slice(lastIndex, match.index))
        }
        parts.push(
            <Link key={match.index} to={url} target="_blank" subtle>
                {slackLabel || url}
            </Link>
        )
        lastIndex = match.index + (slackUrl ? raw.length : url.length)
    }
    if (lastIndex < description.length) {
        parts.push(description.slice(lastIndex))
    }
    return parts
}
