import { scrubUrlForLogs } from '~/common/utils/scrub-url-for-logs'

declare const logger: any
declare const request: any
declare const event: any
declare function addLog(level: string, message: string): void

function loggerCalls(url: string, webhookUrl: string) {
    // ruleid: log-url-not-scrubbed-ts
    logger.info('fetching', { url })
    // ruleid: log-url-not-scrubbed-ts
    logger.warn(`request to ${request.url} failed`)
    // ruleid: log-url-not-scrubbed-ts
    console.error('webhook failed', webhookUrl)
    // ruleid: log-url-not-scrubbed-ts
    logger.info('event', { page: event.properties['$current_url'] })

    // ok: log-url-not-scrubbed-ts
    logger.info('fetching', { url: scrubUrlForLogs(url) })
    // ok: log-url-not-scrubbed-ts
    logger.warn(`request to ${scrubUrlForLogs(request.url)} failed`)
    // ok: log-url-not-scrubbed-ts
    logger.info('fetching', { origin: new URL(url).origin })
    // ok: log-url-not-scrubbed-ts
    logger.info('fetching', { status: 200 })
}

function messagesJoinedLater(globals: any) {
    const messages = ['Function completed.']
    messages.push(`Event: '${globals.event.url}'`)
    // ruleid: log-url-not-scrubbed-ts
    addLog('debug', messages.join(' '))

    const scrubbed = ['Function completed.']
    scrubbed.push(`Event: '${scrubUrlForLogs(globals.event.url)}'`)
    // ok: log-url-not-scrubbed-ts
    addLog('debug', scrubbed.join(' '))
}

function scrubbedLocal(url: string) {
    const scrubbedUrl = scrubUrlForLogs(url)
    // ok: log-url-not-scrubbed-ts
    logger.info('fetching', { url: scrubbedUrl })
}

function unsafeLocal(unsafeUrl: string) {
    // ruleid: log-url-not-scrubbed-ts
    logger.info('fetching', unsafeUrl)
}

function serializedOrJoinedFirst(url: string, globals: any) {
    // ruleid: log-url-not-scrubbed-ts
    logger.info(JSON.stringify({ url }))
    // ruleid: log-url-not-scrubbed-ts
    logger.warn(String(url))

    const parts = ['Function completed.']
    parts.push(`Event: '${globals.event.url}'`)
    const message = parts.join(' ')
    // ruleid: log-url-not-scrubbed-ts
    addLog('debug', message)
}

function resultLogs(result: any, invocation: any) {
    // ruleid: log-url-not-scrubbed-ts
    result.logs.push({ level: 'info', message: `Fetched ${invocation.state.fetchUrl}` })
}
