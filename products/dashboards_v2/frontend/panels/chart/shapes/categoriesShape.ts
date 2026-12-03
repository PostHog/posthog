import type { Series } from '@posthog/quill-charts'

import { defineShape } from '../chartTypeDefinition'
import { categoriesFromFrames } from '../data/frameShapes'

export const categoriesShape = defineShape<Series[]>('Categories', (frames) => {
    const categories = categoriesFromFrames(frames)
    return categories.length > 0 ? categories : null
})
