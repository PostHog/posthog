/** The box every line of an empty note's detail sits in, so rows, facts and progress read as one set. */
export function FeedNoteBox({ children }: { children: React.ReactNode }): JSX.Element {
    return (
        <div className="flex min-h-14 items-center gap-3 rounded border bg-surface-secondary px-3 py-2 text-left">
            {children}
        </div>
    )
}
