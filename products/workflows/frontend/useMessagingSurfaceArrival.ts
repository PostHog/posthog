import { useActions, useMountedLogic } from 'kea'
import { useEffect } from 'react'

import { Scene } from 'scenes/sceneTypes'

import { messagingSurfaceArrivalLogic } from './messagingSurfaceArrivalLogic'

export function useMessagingSurfaceArrival(sceneId: Scene, shown = true): void {
    useMountedLogic(messagingSurfaceArrivalLogic)
    const { showScene } = useActions(messagingSurfaceArrivalLogic)
    useEffect(() => showScene(sceneId, shown), [showScene, sceneId, shown])
}
