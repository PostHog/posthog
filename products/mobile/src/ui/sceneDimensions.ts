import { createContext } from 'react'

export interface SceneSize {
    width: number
    height: number
}

export const SceneDimensionsContext = createContext<SceneSize | null>(null)
export const AppLayoutViewportContext = createContext<SceneSize | null>(null)
