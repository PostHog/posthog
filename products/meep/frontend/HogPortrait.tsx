import './meepArt.scss'

import { useState } from 'react'

import astronaut from '../desktop/apps/meep/assets/max/astronaut.png'
import beanie from '../desktop/apps/meep/assets/max/beanie.png'
import bigfoot from '../desktop/apps/meep/assets/max/bigfoot.png'
import blushing from '../desktop/apps/meep/assets/max/blushing.png'
import chef from '../desktop/apps/meep/assets/max/chef.png'
import classic from '../desktop/apps/meep/assets/max/classic.png'
import construction from '../desktop/apps/meep/assets/max/construction.png'
import cowboy from '../desktop/apps/meep/assets/max/cowboy.png'
import crown from '../desktop/apps/meep/assets/max/crown.png'
import dinosaur from '../desktop/apps/meep/assets/max/dinosaur.png'
import glasses from '../desktop/apps/meep/assets/max/glasses.png'
import graduate from '../desktop/apps/meep/assets/max/graduate.png'
import headphones from '../desktop/apps/meep/assets/max/headphones.png'
import lawyer from '../desktop/apps/meep/assets/max/lawyer.png'
import painter from '../desktop/apps/meep/assets/max/painter.png'
import party from '../desktop/apps/meep/assets/max/party.png'
import pirate from '../desktop/apps/meep/assets/max/pirate.png'
import redEyes from '../desktop/apps/meep/assets/max/red-eyes.png'
import scientist from '../desktop/apps/meep/assets/max/scientist.png'
import scuba from '../desktop/apps/meep/assets/max/scuba.png'
import sleepy from '../desktop/apps/meep/assets/max/sleepy.png'
import sunglasses from '../desktop/apps/meep/assets/max/sunglasses.png'
import viking from '../desktop/apps/meep/assets/max/viking.png'
import wizard from '../desktop/apps/meep/assets/max/wizard.png'

const portraits: Record<string, string> = {
    classic,
    lawyer,
    sunglasses,
    'red-eyes': redEyes,
    dinosaur,
    bigfoot,
    glasses,
    blushing,
    astronaut,
    chef,
    wizard,
    pirate,
    construction,
    headphones,
    beanie,
    crown,
    party,
    sleepy,
    cowboy,
    viking,
    scuba,
    graduate,
    scientist,
    painter,
}

export const portraitSlugs = Object.keys(portraits)
export const hogColors = ['ink', 'orange', 'teal', 'plum', 'mustard', 'moss', 'brick']

export function HogPortrait({
    topic,
    size,
}: {
    topic: { id: string; icon?: { hedgehog: string; color?: string } | null }
    size: number
}): JSX.Element {
    const [glancing, setGlancing] = useState(false)
    const slugs = portraitSlugs
    const saved = topic.icon?.hedgehog
    let slug = saved ?? slugs[parseInt(topic.id.slice(0, 2), 16) % 16]
    if (!Object.hasOwn(portraits, slug)) {
        let hash = 0n
        for (const byte of new TextEncoder().encode(slug)) {
            hash = BigInt.asUintN(64, hash * 31n + BigInt(byte))
        }
        slug = slugs[Number(hash % BigInt(slugs.length))]
    }
    return (
        <>
            <img
                src={portraits[slug]}
                width={size}
                height={size}
                alt=""
                data-meep-portrait={slug}
                className="MeepPortrait shrink-0 object-contain"
                onPointerEnter={() => setGlancing(true)}
            />
            {glancing && <span className="MeepPreload" data-meep-preload={slug} aria-hidden />}
        </>
    )
}
