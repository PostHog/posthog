import { IconTarget } from '@posthog/icons'
import { Badge, Button } from '@posthog/quill'

import { ProductSetupPopover } from 'lib/components/ProductSetup'
import { useProductSetupButton } from 'lib/components/ProductSetup/useProductSetupButton'

export function ReplayQuickStartButton(): JSX.Element | null {
    const {
        shouldShowButton,
        selectedProduct,
        isOpen,
        isDismissed,
        remainingCount,
        shouldShowSetup,
        showPulse,
        toggle,
        close,
        setSelectedProduct,
    } = useProductSetupButton()

    if (!shouldShowButton) {
        return null
    }

    const minimized = isDismissed && !isOpen
    const showIndicator = remainingCount > 0 && (minimized || (shouldShowSetup && (!showPulse || !isOpen)))
    const pulse = showIndicator && showPulse && !minimized

    return (
        <ProductSetupPopover
            visible={isOpen}
            onClickOutside={close}
            selectedProduct={selectedProduct}
            onSelectProduct={setSelectedProduct}
        >
            <Button
                variant="outline"
                size={minimized ? 'icon' : 'default'}
                onClick={toggle}
                aria-pressed={isOpen}
                tooltip={minimized ? 'Quick start (click to expand)' : undefined}
                aria-label="Quick start"
                data-attr={minimized ? 'global-product-setup-button-minimized' : 'global-product-setup-button'}
            >
                <IconTarget />
                {!minimized && 'Quick start'}
                {pulse ? (
                    <span className="relative flex size-3">
                        <span className="absolute inline-flex size-full animate-ping rounded-full bg-destructive-foreground opacity-75" />
                        <span className="relative inline-flex size-3 rounded-full bg-destructive-foreground" />
                    </span>
                ) : (
                    showIndicator && <Badge>{remainingCount}</Badge>
                )}
            </Button>
        </ProductSetupPopover>
    )
}
