import { Link } from 'lib/lemon-ui/Link'

// Matches a Slack-style `<url|label>` (label optional) or a bare URL. Neither Slack capture may cross another `<`,
// so a run of unclosed `<https://…|` openers is scanned once instead of once per opener.
const DESCRIPTION_LINK_REGEX = /<(https?:\/\/[^<|>\s]+)(?:\|([^<>]*))?>|(https?:\/\/[^\s<]+)/g

const TRAILING_PUNCTUATION = new Set(['.', ',', ';', ':', '!', '?', "'", '"'])
const CLOSER_FOR_OPENER: Record<string, string> = { '(': ')', '[': ']', '{': '}' }
const CLOSERS = new Set(Object.values(CLOSER_FOR_OPENER))

// URL parsing treats the full-width dots as `.`, so a reader and the browser both see them as hostname separators.
const HOSTNAME_DOTS = /[.。．｡]/
const NON_HOSTNAME_CHARACTERS = /[^\p{L}\p{M}\p{N}_.。．｡-]+/u
const TOP_LEVEL_DOMAIN = /^\p{L}[\p{L}\p{M}\p{N}-]+$/u
const IPV4_OCTET = /^\d{1,3}$/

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

function parseHostname(url: string): string | null {
    try {
        return new URL(url).hostname
    } catch {
        return null
    }
}

function looksLikeHostname(token: string): boolean {
    const labels = token.split(HOSTNAME_DOTS).filter(Boolean)
    if (labels.length < 2) {
        return false
    }
    return (
        TOP_LEVEL_DOMAIN.test(labels[labels.length - 1]) ||
        (labels.length === 4 && labels.every((label) => IPV4_OCTET.test(label)))
    )
}

// A Slack-style label replaces the href in the rendered text, so a label such as `us.posthog.com/settings` on a link
// to another site hides where the link goes. Descriptions can come from workflow variables, so the label is untrusted.
// Show the label only when every hostname in it is the host of the href, and show the URL itself otherwise.
function linkText(url: string, label: string | undefined): string {
    if (!label) {
        return url
    }
    const urlHostname = parseHostname(url)
    const labelHostnames = label.split(NON_HOSTNAME_CHARACTERS).filter(looksLikeHostname)
    const labelMatchesUrl = labelHostnames.every(
        (hostname) => urlHostname !== null && parseHostname(`http://${hostname}`) === urlHostname
    )
    return labelMatchesUrl ? label : url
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
