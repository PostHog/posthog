import { ReactNode } from 'react'

import { todayBootSkeletonLayout } from '../todayBootLayout'
import { TodayAppSkeleton } from './TodayAppSkeleton'

// Read once per page load, so every boot stage agrees on whether to draw the skeleton.
const BOOT_LAYOUT = todayBootSkeletonLayout()

export function TodayBootFallback({ fallback, notice }: { fallback: ReactNode; notice?: ReactNode }): JSX.Element {
    return BOOT_LAYOUT ? <TodayAppSkeleton layout={BOOT_LAYOUT} notice={notice} /> : <>{fallback}</>
}
