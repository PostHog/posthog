import { Link } from 'lib/lemon-ui/Link'

// Matches a Slack-style `<url|label>` (label optional) or a bare URL. Neither Slack capture may cross another `<`,
// so a run of unclosed `<https://…|` openers is scanned once instead of once per opener.
const DESCRIPTION_LINK_REGEX = /<(https?:\/\/[^<|>\s]+)(?:\|([^<>]*))?>|(https?:\/\/[^\s<]+)/g

const TRAILING_PUNCTUATION = new Set(['.', ',', ';', ':', '!', '?', "'", '"'])
const CLOSER_FOR_OPENER: Record<string, string> = { '(': ')', '[': ']', '{': '}' }
const CLOSERS = new Set(Object.values(CLOSER_FOR_OPENER))

const SLACK_TRUNCATION = '…'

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

// Slack shortens a long label by replacing the middle of the URL with `…`. The part before `…` must contain the
// whole host and port, so a label such as `posthog.com…` cannot hide a destination like `posthog.com.example`.
function labelShowsUrl(url: string, label: string): boolean {
    const destination = url.replace(/^https?:\/\//, '')
    const parts = label.split(SLACK_TRUNCATION)
    if (parts.length === 1) {
        return label === destination
    }
    if (parts.length > 2) {
        return false
    }
    const [head, tail] = parts
    const authority = destination.split(/[/?#]/)[0]
    return (
        head.startsWith(authority) &&
        destination.startsWith(head) &&
        destination.endsWith(tail) &&
        head.length + tail.length <= destination.length
    )
}

// Workflow variables can supply labels, so a label replaces the URL only when it shows the same destination.
function linkText(url: string, label: string | undefined): string {
    return label && labelShowsUrl(url, label) ? label : url
}

// Each text segment gets its own element. Page-translation extensions replace bare text nodes, and React then fails
// to update or remove them (see the bare text node rule in frontend/src/AGENTS.md).
export function linkifyCustomerTaskDescription(description: string): JSX.Element[] {
    const parts: JSX.Element[] = []
    let lastIndex = 0
    for (const match of description.matchAll(DESCRIPTION_LINK_REGEX)) {
        const [raw, slackUrl, slackLabel, bareUrl] = match
        const url = slackUrl ?? trimBareUrl(bareUrl)
        if (!/^https?:\/\/./.test(url)) {
            continue
        }
        if (match.index > lastIndex) {
            parts.push(<span key={`text-${lastIndex}`}>{description.slice(lastIndex, match.index)}</span>)
        }
        parts.push(
            <Link key={`link-${match.index}`} to={url} target="_blank" subtle>
                {linkText(url, slackLabel)}
            </Link>
        )
        lastIndex = match.index + (slackUrl ? raw.length : url.length)
    }
    if (lastIndex < description.length) {
        parts.push(<span key={`text-${lastIndex}`}>{description.slice(lastIndex)}</span>)
    }
    return parts
}
