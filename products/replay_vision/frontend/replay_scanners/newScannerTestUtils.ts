import { mswServer } from '~/mocks/jest'
import { Mocks, mocksToHandlers } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'

export interface NewScannerApiSpies {
    createSpy: jest.Mock
    draftSpy: jest.Mock
}

export function setUpNewScannerTest(extraMocks: Mocks = {}): NewScannerApiSpies {
    const createSpy = jest.fn(() => [201, { id: 'created-scanner' }])
    const draftSpy = jest.fn(() => [200, {}])
    mswServer.use(
        ...mocksToHandlers({
            ...extraMocks,
            get: {
                '/api/projects/:team/vision/scanners/:id/': () => [404, {}],
                ...extraMocks.get,
            },
            post: {
                '/api/projects/:team/vision/scanners/': createSpy,
                '/api/projects/:team/vision/scanners/draft/': draftSpy,
                ...extraMocks.post,
            },
        })
    )
    // The draft layer persists form edits to localStorage and the cross-product hand-off
    // marker to sessionStorage; without a reset, one test's state bleeds into the next.
    localStorage.clear()
    sessionStorage.clear()
    initKeaTests()
    return { createSpy, draftSpy }
}
