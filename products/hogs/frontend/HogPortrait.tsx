import './hogsArt.scss'

import { useState } from 'react'

import astronaut from '../assets/max/astronaut.png'
import beanie from '../assets/max/beanie.png'
import bigfoot from '../assets/max/bigfoot.png'
import blushing from '../assets/max/blushing.png'
import chef from '../assets/max/chef.png'
import classic from '../assets/max/classic.png'
import construction from '../assets/max/construction.png'
import cowboy from '../assets/max/cowboy.png'
import crown from '../assets/max/crown.png'
import dinosaur from '../assets/max/dinosaur.png'
import glasses from '../assets/max/glasses.png'
import graduate from '../assets/max/graduate.png'
import headphones from '../assets/max/headphones.png'
import lawyer from '../assets/max/lawyer.png'
import painter from '../assets/max/painter.png'
import party from '../assets/max/party.png'
import pirate from '../assets/max/pirate.png'
import redEyes from '../assets/max/red-eyes.png'
import scientist from '../assets/max/scientist.png'
import scuba from '../assets/max/scuba.png'
import sleepy from '../assets/max/sleepy.png'
import sunglasses from '../assets/max/sunglasses.png'
import viking from '../assets/max/viking.png'
import wizard from '../assets/max/wizard.png'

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
                data-hogs-portrait={slug}
                className="HogsPortrait shrink-0 object-contain"
                onPointerEnter={() => setGlancing(true)}
            />
            {glancing && <span className="HogsPreload" data-hogs-preload={slug} aria-hidden />}
        </>
    )
}
