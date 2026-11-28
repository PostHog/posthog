import { useContext } from 'react'

import { SpinnerOverlay } from 'lib/lemon-ui/Spinner/Spinner'

import { SceneLoadingFallbackContext } from '~/layout/scenes/sceneLoadingFallbackContext'

export function SceneLoadingFallback({ showSpinner }: { showSpinner: boolean }): JSX.Element {
    const layoutFallback = useContext(SceneLoadingFallbackContext)
    return layoutFallback ?? <SpinnerOverlay sceneLevel visible={showSpinner} />
}
