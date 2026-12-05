import { Highlight } from '@posthog/quill'

export function HogSearchMatch({ text, query }: { text: string; query: string }): JSX.Element {
    const at = query ? text.toLowerCase().indexOf(query.toLowerCase()) : -1
    if (at < 0) {
        return <>{text}</>
    }
    return (
        <>
            {text.slice(0, at)}
            <Highlight color="yellow">{text.slice(at, at + query.length)}</Highlight>
            {text.slice(at + query.length)}
        </>
    )
}
