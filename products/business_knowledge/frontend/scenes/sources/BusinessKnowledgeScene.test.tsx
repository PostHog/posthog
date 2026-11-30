import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useActions, useValues } from 'kea'
import { type ReactNode } from 'react'

import { KnowledgeSource } from './businessKnowledgeLogic'
import { BusinessKnowledgeScene } from './BusinessKnowledgeScene'

jest.mock('kea', () => ({
    ...jest.requireActual('kea'),
    useValues: jest.fn(),
    useActions: jest.fn(),
}))

jest.mock('kea-router', () => ({
    ...jest.requireActual('kea-router'),
    router: {
        actions: { push: jest.fn() },
        values: { location: { pathname: '/business-knowledge' }, searchParams: {}, hashParams: {} },
    },
}))

jest.mock('lib/hooks/useFeatureFlag', () => ({
    useFeatureFlag: (): boolean => true,
}))

jest.mock('~/layout/scenes/components/SceneContent', () => ({
    SceneContent: ({ children }: { children: ReactNode }): JSX.Element => <>{children}</>,
}))

jest.mock('~/layout/scenes/components/SceneTitleSection', () => ({
    SceneTitleSection: (): null => null,
}))

jest.mock('../../components/BusinessKnowledgeTabs/BusinessKnowledgeTabs', () => ({
    BusinessKnowledgeTabs: (): null => null,
}))

jest.mock('../../components/CreateKnowledgeSourceModal/CreateKnowledgeSourceModal', () => ({
    CreateKnowledgeSourceModal: (): null => null,
}))

jest.mock('./businessKnowledgeLogic', () => ({
    businessKnowledgeLogic: {},
    REFRESH_INTERVAL_OPTIONS: [],
}))

jest.mock('scenes/urls', () => ({
    urls: {
        businessKnowledge: (): string => '/business-knowledge',
        businessKnowledgeSource: (id: string): string => `/business-knowledge/${id}`,
        businessKnowledgeSettings: (): string => '/business-knowledge/settings',
    },
}))

function makeSource(overrides: Partial<KnowledgeSource> = {}): KnowledgeSource {
    return {
        id: '11111111-1111-1111-1111-111111111111',
        team_id: 1,
        name: 'Refund policy',
        source_type: 'text',
        is_generated: true,
        status: 'ready',
        error_message: '',
        document_count: 1,
        chunk_count: 3,
        created_at: '2026-09-01T12:00:00Z',
        updated_at: '2026-09-01T12:00:00Z',
        source_url: '',
        last_refresh_at: null,
        last_refresh_status: 'success',
        last_refresh_error: '',
        refresh_interval: 'manual',
        next_refresh_at: null,
        has_unsafe_documents: false,
        embedding_status: 'completed',
        learned_from_ticket_number: 42,
        learned_from_ticket_url: 'https://us.posthog.com/project/1/support/tickets/42',
        crawl_mode: 'single',
        crawl_config: {},
        original_filename: '',
        file_content_type: '',
        file_size_bytes: null,
        always_include: false,
        library_ids: [],
        cited_run_count: 0,
        last_cited_at: null,
        ...overrides,
    }
}

describe('BusinessKnowledgeScene', () => {
    beforeEach(() => {
        jest.clearAllMocks()
        ;(useActions as jest.Mock).mockReturnValue({
            openCreateModal: jest.fn(),
            deleteSource: jest.fn(),
            refreshSource: jest.fn(),
            setSearchTerm: jest.fn(),
            setSourceTypeFilter: jest.fn(),
            setAddedByFilter: jest.fn(),
            setLibraryScope: jest.fn(),
            push: jest.fn(),
        })
        ;(useValues as jest.Mock).mockReturnValue({
            sources: [makeSource()],
            sourcesLoading: false,
            readyCount: 1,
            totalChunks: 3,
            refreshingIds: [],
            searchTerm: '',
            sourceTypeFilter: 'all',
            addedByFilter: 'all',
            libraries: [],
            libraryScope: 'all',
        })
    })

    afterEach(() => {
        cleanup()
    })

    it('picks the added-by filter from the dropdown', () => {
        const setAddedByFilter = jest.fn()
        ;(useActions as jest.Mock).mockReturnValue({
            openCreateModal: jest.fn(),
            deleteSource: jest.fn(),
            refreshSource: jest.fn(),
            setSearchTerm: jest.fn(),
            setSourceTypeFilter: jest.fn(),
            setAddedByFilter,
            push: jest.fn(),
        })
        ;(useValues as jest.Mock).mockReturnValue({
            sources: [],
            sourcesLoading: false,
            readyCount: 0,
            totalChunks: 0,
            refreshingIds: [],
            searchTerm: '',
            sourceTypeFilter: 'all',
            addedByFilter: 'all',
            libraries: [],
            libraryScope: 'all',
        })
        render(<BusinessKnowledgeScene />)

        fireEvent.click(screen.getByText('All sources'))
        fireEvent.click(screen.getByText('Learned'))

        expect(setAddedByFilter).toHaveBeenCalledWith('learned')
    })

    it('selects a row from its checkbox without opening the source', () => {
        const push = jest.fn()
        ;(useActions as jest.Mock).mockReturnValue({ push, addSourcesToLibrary: jest.fn() })
        render(<BusinessKnowledgeScene />)

        fireEvent.click(screen.getByLabelText('Select Refund policy'))

        expect(push).not.toHaveBeenCalled()
        expect(screen.getByText('Add to library')).toBeInTheDocument()
    })

    it('links the source name to its detail page and keeps the learned ticket link', () => {
        render(<BusinessKnowledgeScene />)

        const source = makeSource()
        expect(screen.getByText('Refund policy').closest('a')).toHaveAttribute(
            'href',
            `/business-knowledge/${source.id}`
        )
        expect(screen.getByText('Learned from ticket #42')).toBeInTheDocument()
        expect(screen.getByText('Learned from ticket #42').closest('a')).toHaveAttribute(
            'href',
            '/project/1/support/tickets/42'
        )
        expect(screen.getByText('Learned')).toBeInTheDocument()
        expect(screen.queryByLabelText('Edit')).not.toBeInTheDocument()
        expect(screen.getByLabelText('Delete')).toBeInTheDocument()
    })
})
