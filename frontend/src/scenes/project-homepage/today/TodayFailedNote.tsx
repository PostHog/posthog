export function TodayFailedNote({
    text,
    onRetry,
    dataAttr,
}: {
    text: string
    onRetry: () => void
    dataAttr: string
}): JSX.Element {
    return (
        <p className="TodayHome__note">
            <span>{text} </span>
            <button type="button" className="TodayHome__noteLink" onClick={onRetry} data-attr={dataAttr}>
                Try again
            </button>
        </p>
    )
}
