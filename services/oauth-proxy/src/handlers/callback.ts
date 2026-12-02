import { isClientCallbackPath } from '@/lib/constants'
import { deletePendingCallback, getPendingCallback, isFlowCompleted, markFlowCompleted, putCodeRoute } from '@/lib/kv'

/**
 * OAuth Callback Interception — proxy receives the regional server's callback
 * and forwards to the client's original redirect_uri.
 *
 * This prevents the client from ever seeing the regional server URL, ensuring
 * the client always sends the token exchange back through the proxy.
 */
export async function handleCallback(request: Request, kv: KVNamespace): Promise<Response> {
    const url = new URL(request.url)
    if (!isClientCallbackPath(url.pathname)) {
        return new Response('Unknown callback path', { status: 400 })
    }

    const state = url.searchParams.get('state')
    if (!state) {
        return new Response('Missing state parameter', { status: 400 })
    }

    const record = await getPendingCallback(kv, url.pathname, state)
    // A switch to another region leaves the flow's other records in place, so finishing any of them ends the flow.
    const flowId = record?.flow_id ?? state
    if (!record || (await isFlowCompleted(kv, flowId))) {
        return new Response('State expired or invalid', { status: 400 })
    }

    // A transient KV failure here should not turn an already-verified callback into a 500.
    try {
        await deletePendingCallback(kv, url.pathname, state)
    } catch {
        console.warn(JSON.stringify({ handler: 'callback', error: 'pending_callback_delete_failed' }))
    }
    try {
        await markFlowCompleted(kv, flowId)
    } catch {
        console.warn(JSON.stringify({ handler: 'callback', error: 'completed_flow_put_failed' }))
    }

    const code = url.searchParams.get('code')
    if (code && record.region && record.client_id) {
        try {
            await putCodeRoute(kv, code, {
                region: record.region,
                redirect_uri: record.redirect_uri,
                client_id: record.client_id,
            })
        } catch {
            console.warn(JSON.stringify({ handler: 'callback', error: 'code_route_put_failed' }))
        }
    }

    const clientUrl = new URL(record.redirect_uri)
    for (const [key, value] of url.searchParams.entries()) {
        if (key === 'state') {
            continue
        }
        clientUrl.searchParams.set(key, value)
    }
    if (record.state !== null) {
        clientUrl.searchParams.set('state', record.state)
    }

    return Response.redirect(clientUrl.toString(), 302)
}
