import { render, screen } from '@testing-library/react-native'
import type { ReactElement, RefObject } from 'react'
import { Text, type ViewInstance } from 'react-native'

import { OverlayHost, OverlayPortal } from './OverlayPortal'
import { ScreenBlur, useGlassBlurTarget, useScreenBlurTarget } from './ScreenBlur'

jest.mock(
    'react-native-safe-area-context',
    () => jest.requireActual('react-native-safe-area-context/jest/mock').default
)

function TargetProbe({ name, explicit }: { name: string; explicit?: RefObject<ViewInstance | null> }): ReactElement {
    const target = useGlassBlurTarget(explicit)
    return <Text testID={name}>{target ? 'samples' : 'solid'}</Text>
}

function PortalProbe({ name }: { name: string }): ReactElement {
    const target = useScreenBlurTarget()
    return (
        <OverlayPortal>
            <TargetProbe name={name} explicit={target} />
        </OverlayPortal>
    )
}

test('only glass outside the Android blur target can sample it', () => {
    render(
        <OverlayHost>
            <ScreenBlur chrome={<TargetProbe name="header" />}>
                <TargetProbe name="inline" />
                <PortalProbe name="outside-portal" />
                <OverlayHost>
                    <PortalProbe name="inside-portal" />
                </OverlayHost>
            </ScreenBlur>
        </OverlayHost>
    )
    expect(screen.getByTestId('header')).toHaveTextContent('samples')
    expect(screen.getByTestId('inline')).toHaveTextContent('solid')
    expect(screen.getByTestId('inside-portal')).toHaveTextContent('solid')
    expect(screen.getByTestId('outside-portal')).toHaveTextContent('samples')
})
