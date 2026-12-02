import { useActions, useMountedLogic, useValues } from 'kea'
import { useEffect } from 'react'

import { sceneLogic } from 'scenes/sceneLogic'
import { Scene } from 'scenes/sceneTypes'

import { messagingSurfaceArrivalLogic } from './messagingSurfaceArrivalLogic'

export function useMessagingSurfaceArrival(sceneId: Scene, tab: string | null): void {
    useMountedLogic(messagingSurfaceArrivalLogic)
    const { showScene } = useActions(messagingSurfaceArrivalLogic)
    const { sceneParams } = useValues(sceneLogic)
    useEffect(() => showScene(sceneId, tab), [showScene, sceneId, tab, sceneParams])
}
