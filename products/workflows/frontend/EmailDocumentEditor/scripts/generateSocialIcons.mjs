// Writes the social icon images that emails link to, into frontend/public/email/social/<style>/<network>.png.
// Run from the repo root after changing a network or a style: node products/workflows/frontend/EmailDocumentEditor/scripts/generateSocialIcons.mjs
// Glyphs come from @ant-design/icons-svg (MIT). Keep the networks and styles in step with emailSocialIcons.ts.
// Neither package is a direct dependency, so both are read from pnpm's store, where other packages install them.
import { mkdirSync, readdirSync } from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'

const root = process.cwd()
const store = path.join(root, 'node_modules/.pnpm')
const require = createRequire(import.meta.url)
const fromStore = (prefix, name) => {
    const folder = readdirSync(store)
        .filter((entry) => entry.startsWith(prefix))
        .sort()
        .pop()
    if (!folder) {
        throw new Error(`${name} isn't in ${store}. Run pnpm install first.`)
    }
    return path.join(store, folder, 'node_modules', name)
}
const sharp = require(fromStore('sharp@', 'sharp'))
const antIcons = fromStore('@ant-design+icons-svg@', '@ant-design/icons-svg')
const icon = (name) => require(path.join(antIcons, 'lib/asn', name)).default.icon

const SIZE = 144

function glyphFrom(name, keepSubpaths) {
    const definition = icon(name)
    const paths = definition.children.map((child) => {
        if (!keepSubpaths) {
            return child.attrs.d
        }
        const subpaths = child.attrs.d.split(/(?=[Mm])/)
        return subpaths.slice(keepSubpaths[0], keepSubpaths[1]).join('')
    })
    return { viewBox: definition.attrs.viewBox, paths }
}

// The ant-design Facebook glyphs are framed, so the bare "f" is cut out of the outlined one's path.
const FACEBOOK_F = {
    viewBox: '64 64 896 896',
    paths: [
        'M663.9 848V602.2h104l15.6-120.7H663.9v-77.1c0-35 9.7-58.8 59.8-58.8h63.9v-108c-11.1-1.5-49-4.8-93.2-4.8-92.2 0-155.3 56.3-155.3 159.6v89H434.9v120.7h104.3V848z',
    ],
}

const NETWORKS = {
    facebook: { color: '#1877F2', glyph: FACEBOOK_F },
    instagram: { color: '#E4405F', glyph: glyphFrom('InstagramOutlined') },
    linkedin: { color: '#0A66C2', glyph: glyphFrom('LinkedinOutlined', [2, 5]) },
    x: { color: '#000000', glyph: glyphFrom('XOutlined') },
    twitter: { color: '#1DA1F2', glyph: glyphFrom('TwitterOutlined') },
    youtube: { color: '#FF0000', glyph: glyphFrom('YoutubeFilled') },
    tiktok: { color: '#000000', glyph: glyphFrom('TikTokOutlined') },
    discord: { color: '#5865F2', glyph: glyphFrom('DiscordOutlined') },
    github: { color: '#181717', glyph: glyphFrom('GithubFilled') },
    reddit: { color: '#FF4500', glyph: glyphFrom('RedditOutlined') },
    whatsapp: { color: '#25D366', glyph: glyphFrom('WhatsAppOutlined') },
    pinterest: { color: '#BD081C', glyph: glyphFrom('PinterestOutlined') },
    medium: { color: '#000000', glyph: glyphFrom('MediumOutlined') },
    spotify: { color: '#1DB954', glyph: glyphFrom('SpotifyOutlined') },
    slack: { color: '#4A154B', glyph: glyphFrom('SlackOutlined') },
    dribbble: { color: '#EA4C89', glyph: glyphFrom('DribbbleOutlined') },
    behance: { color: '#1769FF', glyph: glyphFrom('BehanceOutlined') },
    email: { color: '#7A7A7A', glyph: glyphFrom('MailFilled') },
}

const SHAPES = {
    circle: `<circle cx="${SIZE / 2}" cy="${SIZE / 2}" r="${SIZE / 2}"/>`,
    rounded: `<rect width="${SIZE}" height="${SIZE}" rx="${SIZE * 0.14}"/>`,
    squared: `<rect width="${SIZE}" height="${SIZE}"/>`,
}

const STYLES = {
    circle: { shape: 'circle', tone: 'color' },
    'circle-black': { shape: 'circle', tone: 'black' },
    'circle-white': { shape: 'circle', tone: 'white' },
    rounded: { shape: 'rounded', tone: 'color' },
    'rounded-black': { shape: 'rounded', tone: 'black' },
    squared: { shape: 'squared', tone: 'color' },
    'squared-black': { shape: 'squared', tone: 'black' },
}

function svgFor(network, style) {
    const { shape, tone } = STYLES[style]
    const { color, glyph } = NETWORKS[network]
    const [minX, minY, width] = glyph.viewBox.split(' ').map(Number)
    const box = SIZE * 0.56
    const scale = box / width
    const offset = (SIZE - box) / 2
    const transform = `translate(${offset} ${offset}) scale(${scale}) translate(${-minX} ${-minY})`
    const glyphPaths = glyph.paths.map((d) => `<path d="${d}"/>`).join('')
    if (tone === 'white') {
        // A white shape with the glyph cut through it, so the background behind the email shows in the glyph.
        return `<svg xmlns="http://www.w3.org/2000/svg" width="${SIZE}" height="${SIZE}"><defs><mask id="m"><g fill="#fff">${SHAPES[shape]}</g><g fill="#000" transform="${transform}">${glyphPaths}</g></mask></defs><g fill="#fff" mask="url(#m)">${SHAPES[shape]}</g></svg>`
    }
    return `<svg xmlns="http://www.w3.org/2000/svg" width="${SIZE}" height="${SIZE}"><g fill="${tone === 'black' ? '#000000' : color}">${SHAPES[shape]}</g><g fill="#fff" transform="${transform}">${glyphPaths}</g></svg>`
}

const outDir = path.join(root, 'frontend/public/email/social')
for (const style of Object.keys(STYLES)) {
    mkdirSync(path.join(outDir, style), { recursive: true })
    for (const network of Object.keys(NETWORKS)) {
        await sharp(Buffer.from(svgFor(network, style)))
            .png({ compressionLevel: 9, palette: true })
            .toFile(path.join(outDir, style, `${network}.png`))
    }
}
