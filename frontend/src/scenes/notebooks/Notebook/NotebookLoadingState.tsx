import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonSkeleton } from 'lib/lemon-ui/LemonSkeleton'

import { QuillNotebookLoadingState } from './QuillNotebookLoadingState'

export function NotebookLoadingState(): JSX.Element {
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    if (todayRailNav) {
        return <QuillNotebookLoadingState />
    }

    return (
        <div className="deprecated-space-y-4 px-8 py-4">
            <LemonSkeleton className="w-1/2 h-8" />
            <LemonSkeleton className="w-1/3 h-4" />
            <LemonSkeleton className="h-4" />
            <LemonSkeleton className="h-4" />
        </div>
    )
}
