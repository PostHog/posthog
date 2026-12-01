import { useActions, useMountedLogic } from 'kea'
import { useEffect } from 'react'

import { Scene } from 'scenes/sceneTypes'

import { messagingSurfaceArrivalLogic } from './messagingSurfaceArrivalLogic'

export function useMessagingSurfaceArrival(sceneId: Scene, tab: string | null): void {
    useMountedLogic(messagingSurfaceArrivalLogic)
    const { showScene } = useActions(messagingSurfaceArrivalLogic)
    useEffect(() => showScene(sceneId, tab), [showScene, sceneId, tab])
}
