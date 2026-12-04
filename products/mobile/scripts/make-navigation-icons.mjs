import { execFileSync } from 'node:child_process'
import { mkdirSync, readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const root = new URL('../', import.meta.url)
const icons = {
    home: ['HomeIcon', 24, 2],
    inbox: ['InboxIcon', 24, 2],
    chats: ['SpacesIcon', 24, 2],
    views: ['ViewsIcon', 24, 2],
    errors: ['ErrorTriangleIcon', 24, 2],
    replay: ['RecordingIcon', 24, 2],
    'web-analytics': ['GlobeIcon', 24, 2],
    live: ['LiveIcon', 24, 2],
    experiments: ['FlaskIcon', 24, 2],
    compose: ['ComposeIcon', 24, 2],
    filter: ['FilterIcon', 22, 2],
    more: ['MoreIcon', 22, 0],
    back: ['ChevronLeftIcon', 20, 2, '-6 -2 24 24'],
    next: ['ChevronRightIcon', 20, 2],
    external: ['ExternalLinkIcon', 20, 2],
    play: ['PlayIcon', 20, 0],
    pause: ['PauseIcon', 20, 0],
    close: ['CloseIcon', 20, 2.4],
    done: ['CheckIcon', 20, 2],
}
const destination = new URL('src/ui/icons/native/', root)
mkdirSync(destination, { recursive: true })

function writeIcon(name, size, svg) {
    for (const scale of [1, 2, 3]) {
        const suffix = scale === 1 ? '' : `@${scale}x`
        execFileSync(
            'rsvg-convert',
            [
                '-w',
                String(size * scale),
                '-h',
                String(size * scale),
                '-o',
                fileURLToPath(new URL(`${name}${suffix}.png`, destination)),
            ],
            { input: svg }
        )
    }
}

for (const [name, [component, size, stroke, viewBox = '0 0 24 24']] of Object.entries(icons)) {
    const source = readFileSync(new URL(`src/ui/icons/${component}.tsx`, root), 'utf8')
    const shapes = source.match(/<(?:Path|Rect|Circle)\b[^>]*?\/>/g)
    if (!shapes?.length) throw new Error(`No SVG geometry in ${component}`)
    const geometry = shapes
        .join('')
        .replace(/<(Path|Rect|Circle)/g, (_, tag) => `<${tag.toLowerCase()}`)
        .replace(/=\{([\d.]+)\}/g, '="$1"')
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${viewBox}" width="${size}" height="${size}" fill="${stroke ? 'none' : 'black'}" stroke="${stroke ? 'black' : 'none'}" stroke-width="${stroke}" stroke-linecap="round" stroke-linejoin="round">${geometry}</svg>`
    writeIcon(name, size, svg)
    if (name === 'inbox') {
        const themes = {
            light: { ink: '#1F1F1C', blue: '#1D4AFF' },
            dark: { ink: '#F4F4F2', blue: '#6B8AFF' },
        }
        for (const [scheme, { ink, blue }] of Object.entries(themes)) {
            const unread = svg
                .replace('stroke="black"', `stroke="${ink}"`)
                .replace(
                    geometry,
                    `<defs><mask id="glyph"><rect width="24" height="24" fill="white" stroke="none"/><circle cx="20" cy="4" r="5" fill="black" stroke="none"/></mask></defs><g mask="url(#glyph)">${geometry}</g><circle cx="20" cy="4" r="4" fill="${blue}" stroke="none"/>`
                )
            writeIcon(`inbox-unread-${scheme}`, size, unread)
        }
    }
}
