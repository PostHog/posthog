import { cleanup, render, screen } from '@testing-library/react'
import { FlagIcon, FolderIcon } from 'lucide-react'

import { Breadcrumb, BreadcrumbItem, BreadcrumbLink, BreadcrumbList, BreadcrumbText } from './breadcrumb'

// Base UI gives each render its own element id, which is not part of how the crumb looks.
const markup = (element: HTMLElement): string => element.outerHTML.replace(/ id="[^"]*"/, '')

function Trail({ collapsed }: { collapsed: boolean }): React.ReactElement {
    return (
        <Breadcrumb collapsed={collapsed}>
            <BreadcrumbList>
                <BreadcrumbItem>
                    <BreadcrumbLink collapsible>
                        <FlagIcon />
                        <BreadcrumbText>Feature flags</BreadcrumbText>
                    </BreadcrumbLink>
                </BreadcrumbItem>
                <BreadcrumbItem>
                    <BreadcrumbLink data-attr="unmarked">
                        <FolderIcon />
                        <BreadcrumbText>Onboarding</BreadcrumbText>
                    </BreadcrumbLink>
                </BreadcrumbItem>
            </BreadcrumbList>
        </Breadcrumb>
    )
}

describe('Breadcrumb', () => {
    afterEach(cleanup)

    it('leaves a crumb without collapsible unchanged when the trail collapses', () => {
        const { unmount } = render(<Trail collapsed={false} />)
        const before = markup(screen.getByTestId('unmarked'))
        unmount()

        render(<Trail collapsed />)

        expect(markup(screen.getByTestId('unmarked'))).toBe(before)
    })

    it('keeps the words of a collapsed crumb as its name', () => {
        render(<Trail collapsed />)

        const words = screen.getByText('Feature flags')
        expect(words.closest('[data-slot=breadcrumb-link]')).toBeTruthy()
        expect(words.closest('[hidden], [aria-hidden=true]')).toBeNull()
    })
})
