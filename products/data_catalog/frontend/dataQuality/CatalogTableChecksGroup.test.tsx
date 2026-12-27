import { render } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import { SubjectGroup, subjectDisclosureId } from 'products/data_quality/frontend/overview/dataQualityOverviewLogic'

import { checksSubjectOf } from '../catalogTableRows'
import { CatalogTableChecksGroup } from './CatalogTableChecksGroup'

describe('CatalogTableChecksGroup', () => {
    beforeEach(() => {
        initKeaTests()
    })

    it('renders the disclosure under the id that focus falls back to after a delete', () => {
        const group = {
            subjectKey: 'view:orders',
            subjectName: 'orders',
            subjectType: 'view',
            subjectUuid: 'orders-uuid',
            detailUrl: null,
            checks: [],
            checksTotal: 1,
            checksFailing: 0,
        } as unknown as SubjectGroup

        render(<CatalogTableChecksGroup row={checksSubjectOf(group)} expanded={false} collapsible />)

        expect(document.getElementById(subjectDisclosureId('view:orders'))).not.toBeNull()
    })
})
