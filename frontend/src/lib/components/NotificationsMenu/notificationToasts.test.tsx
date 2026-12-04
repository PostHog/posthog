import '@testing-library/jest-dom'

import { render } from '@testing-library/react'

import { getNotificationIcon } from './notificationToasts'

describe('getNotificationIcon', () => {
    it('gives a workflow failure notice its own icon in the danger color, not the generic bell', () => {
        const { container: workflowFailure } = render(getNotificationIcon('messaging_workflow_failing'))
        const { container: unknownType } = render(getNotificationIcon('unknown_type'))

        expect(workflowFailure.innerHTML).not.toEqual(unknownType.innerHTML)
        expect(workflowFailure.querySelector('svg')).toHaveClass('text-danger')
    })
})
