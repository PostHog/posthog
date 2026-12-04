import { ReactNode } from 'react'

export function New01Sections({
    sections,
}: {
    sections: (false | { key: string; header: ReactNode; content: ReactNode; dataAttr?: string })[]
}): JSX.Element {
    return (
        <div className="grid gap-4 sm:grid-cols-[repeat(auto-fit,minmax(13rem,1fr))]">
            {sections.map(
                (section) =>
                    section && (
                        <section
                            key={section.key}
                            data-attr={section.dataAttr}
                            className="min-w-0 rounded-lg border border-border bg-card p-4 shadow-sm"
                        >
                            <h2 className="mb-3 text-base font-semibold">{section.header}</h2>
                            {section.content}
                        </section>
                    )
            )}
        </div>
    )
}
