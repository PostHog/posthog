import type { LoginKindEnumApi } from 'products/data_warehouse/frontend/generated/api.schemas'

export interface WarehouseLoginActions {
    canRotate: boolean
    canDisable: boolean
    canDelete: boolean
    canReset: boolean
}

// Every login except root can be rotated, switched off and deleted. The root login only has its password reset.
export function warehouseLoginActions(kind: LoginKindEnumApi): WarehouseLoginActions {
    const isRoot = kind === 'root'
    return {
        canRotate: !isRoot,
        canDisable: !isRoot,
        canDelete: !isRoot,
        canReset: isRoot,
    }
}
