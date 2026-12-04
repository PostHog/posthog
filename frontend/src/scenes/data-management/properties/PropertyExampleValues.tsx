import { LemonTag } from '@posthog/lemon-ui'

export function PropertyExampleValues({ values }: { values: string[] | null | undefined }): JSX.Element {
    if (!values?.length) {
        return <span className="text-secondary">-</span>
    }
    return (
        <div className="ph-no-capture flex flex-wrap gap-1">
            {values.map((value) => (
                <LemonTag key={value} type="muted" className="font-mono max-w-40 truncate" title={value}>
                    {value}
                </LemonTag>
            ))}
        </div>
    )
}
