import { useContext } from 'react'

import { SceneLoadingFallbackContext } from '~/layout/scenes/sceneLoadingFallbackContext'

export function SceneLoadingFallback({ fallback }: { fallback: JSX.Element }): JSX.Element {
    return useContext(SceneLoadingFallbackContext) ?? fallback
}
