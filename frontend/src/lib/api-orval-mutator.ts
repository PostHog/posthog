/**
 * Custom orval mutator that wraps PostHog's api module.
 * This allows generated API clients to use the same HTTP client as the rest of the app.
 *
 * Orval calls: apiMutator(url, { method, body, signal, ... })
 */
import api, { getJSONFromSuccessResponse } from 'lib/api'

type HttpMethod = 'GET' | 'POST' | 'PUT' | 'DELETE' | 'PATCH'

function hasBinaryBody(response: Response): boolean {
    const contentType = response.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase()
    return (
        response.ok &&
        response.status !== 204 &&
        !!contentType &&
        contentType !== 'application/json' &&
        !contentType.endsWith('+json')
    )
}

// Generated clients for endpoints that serve files expect a Blob, not parsed JSON.
async function getBodyFromSuccessfulGet(response: Response, url: string): Promise<any> {
    if (hasBinaryBody(response)) {
        return await response.blob()
    }
    return await getJSONFromSuccessResponse(response, 'GET', url)
}

export const apiMutator = async <T>(url: string, options: RequestInit & { method: HttpMethod }): Promise<T> => {
    const { method, body, signal, headers } = options
    // Handle both JSON strings and FormData bodies
    const data = body ? (typeof body === 'string' ? JSON.parse(body) : body) : undefined
    // Convert Headers object to plain object if needed
    let headersObj: Record<string, string> | undefined
    if (headers instanceof Headers) {
        headersObj = {}
        headers.forEach((value, key) => {
            headersObj![key] = value
        })
    } else if (headers) {
        headersObj = headers as Record<string, string>
    }
    const apiOptions = signal ? { signal, headers: headersObj } : { headers: headersObj }

    switch (method) {
        case 'GET':
            return await getBodyFromSuccessfulGet(await api.getResponse(url, apiOptions), url)
        case 'POST':
            return api.create(url, data, apiOptions)
        case 'PUT':
            return api.put(url, data, apiOptions)
        case 'PATCH':
            return api.update(url, data, apiOptions)
        case 'DELETE': {
            // `api.delete` resolves the raw Response. A generated destroy call can still be typed
            // with a body, because a delete endpoint may answer with a status envelope, so parse it
            // the way every other verb does rather than handing the Response to the caller.
            const response = await api.delete(url, apiOptions)
            return await getJSONFromSuccessResponse(response, 'DELETE', url)
        }
        default:
            throw new Error(`Unsupported HTTP method: ${method}`)
    }
}

export default apiMutator
