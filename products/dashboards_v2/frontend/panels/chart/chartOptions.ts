import { z } from 'zod'

import { defineOption } from './chartTypeDefinition'

export const hideLegend = defineOption('hideLegend', 'Hide legend', z.boolean())

export const stack = defineOption('stack', 'Stack bars', z.boolean())

export const orientation = defineOption('orientation', 'Orientation', z.enum(['vertical', 'horizontal']))
