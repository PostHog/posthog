import { ColumnConfigurationApi } from 'products/product_analytics/frontend/generated/api.schemas'

export function promptToRenameView(
    view: ColumnConfigurationApi,
    updateView: (id: string, update: Partial<ColumnConfigurationApi>) => void
): void {
    const newName = prompt('Rename view', view.name)
    if (newName && newName !== view.name) {
        updateView(view.id, { name: newName })
    }
}
