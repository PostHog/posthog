export type Easing = 'linear' | 'easeIn' | 'easeOut' | 'easeInOut'

export interface Camera {
    scale: number
    translateX: number
    translateY: number
    /** Used when moving towards the keyframe that carries this camera. */
    easing?: Easing
}

export type PathCommand =
    | ['M', number, number]
    | ['L', number, number]
    | ['Q', number, number, number, number]
    | ['C', number, number, number, number, number, number]
    | ['Z']

export interface GradientStop {
    offset: number
    color: string
}

export interface LinearGradient {
    x0: number
    y0: number
    x1: number
    y1: number
    stops: GradientStop[]
}

export type NumberFormat = 'compact' | 'grouped' | 'percent'

interface BaseProps {
    opacity?: number
    translateX?: number
    translateY?: number
    scale?: number
    /** Degrees, clockwise. */
    rotation?: number
    /** Pivot for scale and rotation. Defaults to the shape's own x and y, or the origin for paths and arrows. */
    originX?: number
    originY?: number
}

interface Paint {
    fill?: string
    stroke?: string
    strokeWidth?: number
}

interface TextStyle {
    x: number
    y: number
    fontFamily?: string
    fontSize: number
    fontWeight?: number
    align?: 'left' | 'center' | 'right'
    fill: string
}

export interface RectProps extends BaseProps, Paint {
    x: number
    y: number
    width: number
    height: number
    radius?: number
}

export interface CircleProps extends BaseProps, Paint {
    x: number
    y: number
    radius: number
}

export interface TextProps extends BaseProps, TextStyle {
    text: string
}

export interface NumberTextProps extends BaseProps, TextStyle {
    value: number
    format: NumberFormat
}

export interface PathProps extends BaseProps, Paint {
    commands: PathCommand[]
    gradient?: LinearGradient
    /** Fraction of the outline's length that is stroked, from 0 to 1. */
    drawn?: number
}

export interface ArrowProps extends BaseProps {
    x1: number
    y1: number
    x2: number
    y2: number
    head: number
    stroke: string
    strokeWidth?: number
}

export interface ImageProps extends BaseProps {
    src: string
    x: number
    y: number
    width: number
    height: number
}

interface ShapeBase {
    /** Lower layers are drawn first. A shape keeps the layer of its first definition. */
    layer: number
    /** Used when moving towards this definition. */
    easing?: Easing
}

export type ShapeDef =
    | (ShapeBase & { type: 'rect'; props: RectProps })
    | (ShapeBase & { type: 'circle'; props: CircleProps })
    | (ShapeBase & { type: 'text'; props: TextProps })
    | (ShapeBase & { type: 'number'; props: NumberTextProps })
    | (ShapeBase & { type: 'path'; props: PathProps })
    | (ShapeBase & { type: 'arrow'; props: ArrowProps })
    | (ShapeBase & { type: 'image'; props: ImageProps })

export type Shapes = Record<string, ShapeDef>

export interface Keyframe {
    id: string
    /** Time taken to move from this keyframe to the next one. */
    transitionMs: number
    camera?: Camera
    /** Only the shapes that change need to be listed; the rest carry forward. */
    shapes: Shapes
}

export interface ReelScene {
    id: string
    keyframes: Keyframe[]
}

/** The whole piece: an ordered list of scenes drawn on a canvas of a fixed logical size. */
export interface Reel {
    id: string
    width: number
    height: number
    scenes: ReelScene[]
}
