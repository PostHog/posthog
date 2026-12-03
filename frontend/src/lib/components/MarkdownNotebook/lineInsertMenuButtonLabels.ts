export interface LineInsertMenuButtonProps {
    isInsertMenuOpen: boolean
    isToolInsertMenuOpen: boolean
    isVisible: boolean
    onClick: () => void
}

export function getLineInsertMenuButtonLabels({
    isInsertMenuOpen,
    isToolInsertMenuOpen,
    isVisible,
}: LineInsertMenuButtonProps): { tooltip: string; ariaLabel: string; tabIndex: number } {
    return {
        tooltip: isToolInsertMenuOpen ? 'Close menu' : 'Add block',
        ariaLabel: isInsertMenuOpen ? 'Close add block menu' : 'Open add block menu',
        tabIndex: isVisible ? 0 : -1,
    }
}
