import type { Pose, SceneContext } from './content'
import type { Look } from './looks'
import type { NarratorStyle } from './narrator'
import type { Place } from './timing'
import type { Script, ScriptScene } from './types'

/**
 * Everything that gives a walk its look. The plan, the camera and the sampling are shared, so every theme
 * gets the same smooth travel between scenes and only decides what is drawn.
 */
export interface Theme {
    lookFor: (scene: ScriptScene) => Look
    /** The look the walk opens with, before any landscape has risen. */
    opening: (first: Look | undefined) => Look
    /** The look behind the closing card. Without it the card keeps the look of whichever scene came last. */
    closing?: (last: Look | undefined) => Look
    scenePose: (context: SceneContext) => Pose
    /** What the opening place shows while the first line is spoken. */
    coverPose?: (place: Place, script: Script) => Pose
    narrator: NarratorStyle
    grass: boolean
    /** Colour of the big value on the closing card. */
    closingValue: string
}

export type ThemeName = 'nature' | 'poster'
