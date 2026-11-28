import { createContext } from 'react'

/** What a layout shows in the scene's place while the scene's code loads. Null keeps the spinner. */
export const SceneLoadingFallbackContext = createContext<JSX.Element | null>(null)
