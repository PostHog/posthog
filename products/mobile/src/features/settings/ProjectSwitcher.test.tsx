import { fireEvent, render, screen } from '@testing-library/react-native'

import { useAuthStore } from '@/auth/authStore'

import { ProjectSwitcher } from './ProjectSwitcher'

jest.mock('react-native-keyboard-controller', () => jest.requireActual('react-native-keyboard-controller/jest'))
jest.mock('react-native-worklets', () => jest.requireActual('react-native-worklets/src/mock'))
jest.mock('react-native-reanimated', () => ({
    ...jest.requireActual('react-native-reanimated/mock'),
    useReducedMotion: () => true,
}))
jest.mock(
    'react-native-safe-area-context',
    () => jest.requireActual('react-native-safe-area-context/jest/mock').default
)

test('switching to a same-named project in another organization updates Settings and recents', () => {
    const projects = [
        { id: 1, name: 'Production', organizationId: 'a', organizationName: 'Example Studio' },
        { id: 2, name: 'Production', organizationId: 'b', organizationName: 'Example Press' },
    ]
    useAuthStore.setState({
        projects,
        organizations: projects.map((project) => ({ id: project.organizationId, name: project.organizationName })),
        projectId: 1,
        projectName: 'Production',
        recentProjectIds: [],
        reloadAccount: jest.fn().mockResolvedValue(undefined),
    })

    render(<ProjectSwitcher />)
    fireEvent.press(screen.getByTestId('settings-switch-project'))
    expect(screen.getAllByRole('radio')).toHaveLength(1)
    fireEvent.press(screen.getByText('Browse organizations'))
    fireEvent.press(screen.getByRole('button', { name: 'Example Press' }))
    expect(useAuthStore.getState().projectId).toBe(1)
    fireEvent.press(screen.getByRole('radio', { name: 'Production, Example Press' }))

    expect(useAuthStore.getState()).toMatchObject({ projectId: 2, recentProjectIds: [2, 1] })
    fireEvent.press(screen.getByTestId('settings-switch-project'))
    expect(screen.getAllByRole('radio').map((row) => row.props.accessibilityLabel)).toEqual([
        'Production, Example Press',
        'Production, Example Studio',
    ])
})
