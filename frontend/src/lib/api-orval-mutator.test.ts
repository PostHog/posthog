import { apiMutator } from 'lib/api-orval-mutator'

import { useMocks } from '~/mocks/jest'

describe('apiMutator', () => {
    it.each([{ 'X-PostHog-Environment-Id': '2' }, new Headers({ 'X-PostHog-Environment-Id': '2' })])(
        'preserves environment headers and parses a delete response with %p',
        async (headers) => {
            useMocks({
                delete: {
                    '/api/projects/:team_id/probe/:id/': ({ request }) => ({
                        status: 'cancelled',
                        report_id: 7,
                        environment_id: request.headers.get('X-PostHog-Environment-Id'),
                    }),
                },
            })

            const result = await apiMutator('/api/projects/1/probe/2/', { method: 'DELETE', headers })

            expect(result).toEqual({ status: 'cancelled', report_id: 7, environment_id: '2' })
        }
    )

    it('sends a json body on delete', async () => {
        useMocks({
            delete: {
                '/api/projects/:team_id/probe/:id/': async ({ request }) => ({
                    content_type: request.headers.get('Content-Type'),
                    received: await request.json(),
                }),
            },
        })

        const result = await apiMutator('/api/projects/1/probe/2/', {
            method: 'DELETE',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ device_id: 'device-1' }),
        })

        expect(result).toEqual({ content_type: 'application/json', received: { device_id: 'device-1' } })
    })

    it('resolves a binary get as a blob with the served bytes', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/probe/:id/': () =>
                    new Response(new Uint8Array([0x89, 0x50, 0x4e, 0x47]), {
                        headers: { 'Content-Type': 'image/png' },
                    }),
            },
        })

        const result = await apiMutator<Blob>('/api/projects/1/probe/2/', { method: 'GET' })

        expect(result).toBeInstanceOf(Blob)
        expect(result.type).toEqual('image/png')
        expect(Array.from(new Uint8Array(await result.arrayBuffer()))).toEqual([0x89, 0x50, 0x4e, 0x47])
    })

    it('parses a json get', async () => {
        useMocks({ get: { '/api/projects/:team_id/probe/:id/': { status: 'ok' } } })

        const result = await apiMutator('/api/projects/1/probe/2/', { method: 'GET' })

        expect(result).toEqual({ status: 'ok' })
    })

    it('returns null for a delete with no content', async () => {
        useMocks({ delete: { '/api/projects/:team_id/probe/:id/': () => [204] } })

        const result = await apiMutator('/api/projects/1/probe/2/', { method: 'DELETE' })

        expect(result).toBeNull()
    })
})
