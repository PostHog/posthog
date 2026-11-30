/** An entry of the export menu. An entry with `items` opens a submenu of formats. */
export interface DataTableExportMenuItem {
    label: string
    onClick?: () => void
    'data-attr'?: string
    items?: DataTableExportMenuItem[]
}
