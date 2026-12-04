import { IngestionApiServer } from './ingestion-api-server'

describe('IngestionApiServer', () => {
    let server: IngestionApiServer

    beforeEach(() => {
        server = new IngestionApiServer()
    })

    it('reports healthy before any failure', () => {
        expect((server as any).isHealthy().status).toBe('ok')
    })

    it('refuses a pipeline it cannot run instead of starting analytics for it', () => {
        const misconfigured = new IngestionApiServer({ INGESTION_PIPELINE: 'errortracking' })

        expect(() => (misconfigured as any).startPipeline()).toThrow('errortracking')
    })
})
