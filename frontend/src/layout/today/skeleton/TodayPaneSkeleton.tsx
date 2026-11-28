import { TODAY_SKELETON, useTodaySkeletonPhase } from './todaySkeleton'

const SECTIONS = [
    { label: 'w-14', rows: ['w-36', 'w-24', 'w-32'] },
    { label: 'w-16', rows: ['w-28', 'w-40', 'w-20', 'w-32', 'w-24', 'w-36'] },
]

export function TodayPaneSkeleton(): JSX.Element {
    const phase = useTodaySkeletonPhase()
    return (
        // eslint-disable-next-line react/forbid-dom-props
        <div data-quill aria-hidden className="flex flex-col gap-3 px-2 pt-2" style={phase}>
            {SECTIONS.map((section, sectionIndex) => (
                <div key={sectionIndex} className="flex flex-col">
                    <div className="flex h-7 items-center px-2">
                        <div className={`${TODAY_SKELETON} h-2.5 ${section.label}`} />
                    </div>
                    {section.rows.map((width, rowIndex) => (
                        <div key={rowIndex} className="flex h-7 items-center gap-2 px-2">
                            <div className={`${TODAY_SKELETON} size-4 shrink-0 rounded-sm`} />
                            <div className={`${TODAY_SKELETON} h-3 ${width}`} />
                        </div>
                    ))}
                </div>
            ))}
        </div>
    )
}
