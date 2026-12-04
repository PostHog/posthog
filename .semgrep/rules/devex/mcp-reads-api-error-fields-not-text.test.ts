declare const error: { detail: string; body: string; code: string; reason?: string; type?: string }
declare const errorData: { detail?: string } | undefined
declare const drop: { details: string }

// ruleid: mcp-reads-api-error-fields-not-text
if (error.detail.includes('scoped projects')) {
}

// ruleid: mcp-reads-api-error-fields-not-text
const scope = /required scope '([a-z_]+:[a-z_]+)'/.exec(errorData?.detail || '')

// ruleid: mcp-reads-api-error-fields-not-text
const missing = error.body.includes('not found in skill')

// ruleid: mcp-reads-api-error-fields-not-text
const rejected = /^groups\[(\d+)\]/.test(error.detail)

// ruleid: mcp-reads-api-error-fields-not-text
const startsWith = error.detail.startsWith('API key')

// ruleid: mcp-reads-api-error-fields-not-text
const optional = errorData?.detail?.includes('eventsLimit')

// ruleid: mcp-reads-api-error-fields-not-text
const defaulted = (error.detail || '').includes('eventsLimit')

// ruleid: mcp-reads-api-error-fields-not-text
const lowered = error.detail.toLowerCase().includes('not found')

// ruleid: mcp-reads-api-error-fields-not-text
const equal = error.detail === 'Recording not found'

// ruleid: mcp-reads-api-error-fields-not-text
const parsed = JSON.parse(error.body)?.detail === 'Recording not found'

// ok: mcp-reads-api-error-fields-not-text
const billing = error.reason === 'billing_access_required'

// ok: mcp-reads-api-error-fields-not-text
const fileMiss = error.type === 'skill_file_not_found'

// ok: mcp-reads-api-error-fields-not-text
const denied = error.code === 'permission_denied'

// ok: mcp-reads-api-error-fields-not-text
const shown = `PostHog said: ${error.detail}`

// ok: mcp-reads-api-error-fields-not-text
const loss = /^[a-z0-9_ ]{1,64}$/.test(drop.details)

// nosemgrep: mcp-reads-api-error-fields-not-text
const legacy = error.detail.includes('older servers only')
