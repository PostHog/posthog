import gatewayCostsRaw from './llm-costs.json'
import { manualCosts } from './manual-providers'
import type { ModelCostRow } from './types'

const gatewayCosts = gatewayCostsRaw as ModelCostRow[]

// Null prototypes: an event model named `constructor` must not read an inherited member.
export const gatewayCostsByModel: Record<string, ModelCostRow> = Object.create(null)

for (const cost of gatewayCosts) {
    gatewayCostsByModel[cost.model.toLowerCase()] = cost
}

export const manualCostsByModel: Record<string, ModelCostRow | undefined> = Object.create(null)

for (const cost of manualCosts) {
    manualCostsByModel[cost.model.toLowerCase()] = cost
}
