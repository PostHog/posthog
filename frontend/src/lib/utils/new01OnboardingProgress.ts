export const NEW01_CHAPTERS = ['analytics', 'people', 'release', 'monitor', 'automate', 'data'] as const

export type New01Chapter = (typeof NEW01_CHAPTERS)[number]
export type New01ChapterStatus = 'reviewed' | 'skipped'

export const NEW01_CHAPTER_LABELS: Record<New01Chapter, string> = {
    analytics: 'Analytics',
    people: 'People',
    release: 'Release',
    monitor: 'Monitor',
    automate: 'Automate',
    data: 'Data',
}

export interface New01OnboardingScope {
    userId: number
    organizationId: string
    teamId: number
}

export interface New01OnboardingProgress {
    version: 1
    variant: 'new-01'
    currentChapter: New01Chapter
    chapters: Partial<Record<New01Chapter, New01ChapterStatus>>
    nextPath: string | null
}

// These keys and event names are shared with open tabs and must survive deploys.
const STORAGE_PREFIX = 'posthog:onboarding:new-01:v1'
export const NEW01_PROGRESS_CHANGED = 'posthog:onboarding:new-01:progress-changed'
const unpersistedProgress = new Map<string, New01OnboardingProgress>()

export function new01OnboardingStorageKey(scope: New01OnboardingScope): string {
    return `${STORAGE_PREFIX}:${scope.userId}:${scope.organizationId}:${scope.teamId}`
}

export function isNew01Chapter(value: unknown): value is New01Chapter {
    return typeof value === 'string' && NEW01_CHAPTERS.some((chapter) => chapter === value)
}

export function createNew01OnboardingProgress(): New01OnboardingProgress {
    return { version: 1, variant: 'new-01', currentChapter: 'analytics', chapters: {}, nextPath: null }
}

export function readNew01OnboardingProgress(scope: New01OnboardingScope): New01OnboardingProgress | null {
    const key = new01OnboardingStorageKey(scope)
    const fallback = unpersistedProgress.get(key)
    if (fallback) {
        return fallback
    }
    try {
        const raw = localStorage.getItem(key)
        const progress: unknown = raw ? JSON.parse(raw) : null
        if (
            !progress ||
            typeof progress !== 'object' ||
            !('version' in progress) ||
            progress.version !== 1 ||
            !('variant' in progress) ||
            progress.variant !== 'new-01' ||
            !('currentChapter' in progress) ||
            !isNew01Chapter(progress.currentChapter) ||
            !('nextPath' in progress) ||
            !(progress.nextPath === null || typeof progress.nextPath === 'string') ||
            !('chapters' in progress) ||
            !progress.chapters ||
            typeof progress.chapters !== 'object' ||
            Array.isArray(progress.chapters) ||
            !Object.entries(progress.chapters).every(
                ([chapter, status]) => isNew01Chapter(chapter) && (status === 'reviewed' || status === 'skipped')
            )
        ) {
            return null
        }
        return progress as New01OnboardingProgress
    } catch {
        return null
    }
}

export function writeNew01OnboardingProgress(
    scope: New01OnboardingScope,
    progress: New01OnboardingProgress
): New01OnboardingProgress {
    const key = new01OnboardingStorageKey(scope)
    const existing = readNew01OnboardingProgress(scope)
    const merged = { ...progress, chapters: { ...existing?.chapters, ...progress.chapters } }
    try {
        localStorage.setItem(key, JSON.stringify(merged))
        unpersistedProgress.delete(key)
    } catch {
        // Keep leaving onboarding possible in this tab when browser storage is unavailable.
        unpersistedProgress.set(key, merged)
    }
    window.dispatchEvent(new CustomEvent(NEW01_PROGRESS_CHANGED, { detail: key }))
    return merged
}

export function hasStartedNew01Onboarding(scope: New01OnboardingScope): boolean {
    return readNew01OnboardingProgress(scope) !== null
}

export function pendingNew01Chapters(progress: New01OnboardingProgress): New01Chapter[] {
    return NEW01_CHAPTERS.filter((chapter) => !progress.chapters[chapter])
}
