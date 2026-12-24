/** A message marks SQL with backticks, the way the assistant reads it. */
export function MessageWithInlineCode({ message }: { message: string }): JSX.Element {
    return (
        <>
            {message
                .split('`')
                .map((part, index) =>
                    index % 2 === 1 ? <code key={index}>{part}</code> : <span key={index}>{part}</span>
                )}
        </>
    )
}
