/** An entry of the export menu that runs an export or a copy. */
export interface DataTableExportMenuAction {
    label: string
    onClick: () => void
    'data-attr'?: string
    items?: never
}

/** An entry of the export menu that opens a submenu of formats. */
export interface DataTableExportMenuGroup {
    label: string
    items: DataTableExportMenuAction[]
    onClick?: never
    'data-attr'?: never
}

export type DataTableExportMenuItem = DataTableExportMenuAction | DataTableExportMenuGroup
