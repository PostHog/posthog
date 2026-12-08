import type { ReactNode } from 'react'

export const metadata = { title: 'Hedge Club' }

export default function RootLayout({ children }: { children: ReactNode }) {
    return (
        <html lang="en">
            <body>
                <header>
                    <a href="/">Hedge Club</a> · <a href="/signup">Create an account</a>
                </header>
                <main>{children}</main>
            </body>
        </html>
    )
}
