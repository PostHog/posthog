import { parseJSON } from '~/common/utils/json-parse'
import { FetchOptions } from '~/common/utils/request'

/** The one event an internal capture v1 request carried, with the project token taken from its bearer header. */
export function sentInternalEvent(options: Pick<FetchOptions, 'headers' | 'body'> | undefined): Record<string, any> {
    const authorization = (options?.headers as Record<string, string> | undefined)?.Authorization ?? ''
    const [event] = parseJSON(String(options?.body)).batch
    return { token: authorization.replace(/^Bearer /, ''), ...event }
}
