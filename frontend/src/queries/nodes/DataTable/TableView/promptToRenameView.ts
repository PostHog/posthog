import { ColumnConfigurationApi } from 'products/product_analytics/frontend/generated/api.schemas'

/** Asks for a new name and renames the view when the name changed. */
export function promptToRenameView(
    view: ColumnConfigurationApi,
    updateView: (id: string, update: Partial<ColumnConfigurationApi>) => void
): void {
    const newName = prompt('Rename view', view.name)
    if (newName && newName !== view.name) {
        updateView(view.id, { name: newName })
    }
}
