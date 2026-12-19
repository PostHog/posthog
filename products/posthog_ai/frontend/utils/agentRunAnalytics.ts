import posthog from 'posthog-js'

import { inferContentType } from './attachments'

// These events share names and properties with PostHog Desktop
// (products/desktop/packages/shared/src/analytics-events.ts), so one insight covers both apps.
// `surface: 'web'` tells them apart; Desktop events carry `team: 'posthog-code'` instead.
const SURFACE = 'web'

export type PromptSendType = 'new' | 'queued' | 'steer'
export type PromptAttachmentType = 'image' | 'pdf' | 'csv' | 'text' | 'other'

const TEXT_APPLICATION_TYPES = new Set([
    'application/json',
    'application/sql',
    'application/toml',
    'application/xml',
    'application/yaml',
])

function attachmentType(fileName: string): PromptAttachmentType {
    const contentType = inferContentType(fileName)
    if (contentType.startsWith('image/')) {
        return 'image'
    }
    if (contentType === 'application/pdf') {
        return 'pdf'
    }
    if (contentType === 'text/csv') {
        return 'csv'
    }
    if (contentType.startsWith('text/') || TEXT_APPLICATION_TYPES.has(contentType)) {
        return 'text'
    }
    return 'other'
}

/** Counts and coarse kinds only. File names and contents never go into analytics. */
export function attachmentProperties(files: File[]): {
    attachment_count: number
    attachment_types: PromptAttachmentType[]
} {
    return {
        attachment_count: files.length,
        attachment_types: [...new Set(files.map((file) => attachmentType(file.name)))].sort(),
    }
}

export function captureTaskRunStarted(
    taskId: string,
    run: { model?: string | null; runtime_adapter?: string | null; state?: Record<string, unknown> | null }
): void {
    const initialMode = run.state?.initial_permission_mode
    // pinned: analytics event name and properties. Renaming them breaks insights.
    posthog.capture('Task run started', {
        task_id: taskId,
        execution_type: 'cloud',
        model: run.model ?? undefined,
        initial_mode: typeof initialMode === 'string' ? initialMode : undefined,
        adapter: run.runtime_adapter ?? undefined,
        surface: SURFACE,
    })
}

export function capturePromptSent(props: {
    taskId: string
    isInitial: boolean
    content: string
    sendType: PromptSendType
    files: File[]
}): void {
    // pinned: analytics event name and properties. Renaming them breaks insights.
    posthog.capture('Prompt sent', {
        task_id: props.taskId,
        is_initial: props.isInitial,
        execution_type: 'cloud',
        prompt_length_chars: props.content.length,
        send_type: props.sendType,
        ...attachmentProperties(props.files),
        // Desktop's older steer marker, kept so existing steer insights count web steers too.
        ...(props.sendType === 'steer' ? { is_steer: true } : {}),
        surface: SURFACE,
    })
}

/** `category` uses the agent's config categories, as Desktop does: `model`, `thought_level`, `mode`. */
export function captureSessionConfigChanged(
    taskId: string,
    category: 'model' | 'thought_level' | 'mode',
    fromValue: string,
    toValue: string
): void {
    // pinned: analytics event name and properties. Renaming them breaks insights.
    posthog.capture('Session config changed', {
        task_id: taskId,
        category,
        from_value: fromValue,
        to_value: toValue,
        surface: SURFACE,
    })
}
