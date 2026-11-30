import fs from 'fs'
import path from 'path'
import postcss, { AtRule, Root } from 'postcss'
import { createElement, createRef } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { fileURLToPath, pathToFileURL } from 'url'

import { AdventFlowSnow } from './flow/AdventFlowSnow'

const { compileString }: { compileString: (source: string, options: object) => { css: string } } = require('sass')

const fileImporter = {
    canonicalize: (url: string) =>
        url.startsWith('file:') ? new URL(url.endsWith('.scss') ? url : `${url}.scss`) : null,
    load: (url: URL) => ({ contents: fs.readFileSync(fileURLToPath(url), 'utf8'), syntax: 'scss' }),
}

const CONTAINER_UNIT = /\d(cq[whib]|cqmin|cqmax)\b/
const COMPOSITED_PROPERTIES = new Set(['transform', 'opacity'])
const FORBIDDEN_PROPERTIES = new Set(['mix-blend-mode', 'filter', 'backdrop-filter', 'animation-iteration-count'])

function stylesheets(directory: string): string[] {
    return fs.readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
        const file = path.join(directory, entry.name)
        if (entry.isDirectory()) {
            return stylesheets(file)
        }
        return entry.name.endsWith('.scss') ? [file] : []
    })
}

const CUSTOM_PROPERTY_REFERENCE = /^var\(\s*(--[\w-]+)/

function isRepeatCount(value: string): boolean {
    return value === 'infinite' || (/^\d*\.?\d+$/.test(value) && Number(value) > 1)
}

function loopingAnimationNames(roots: Root[]): Set<string> {
    const repeatingProperties = new Set<string>()
    for (const root of roots) {
        root.walkDecls(/^--/, (declaration) => {
            if (isRepeatCount(declaration.value.trim())) {
                repeatingProperties.add(declaration.prop)
            }
        })
    }
    const repeats = (token: string): boolean => {
        const reference = CUSTOM_PROPERTY_REFERENCE.exec(token)
        return reference ? repeatingProperties.has(reference[1]) : isRepeatCount(token)
    }

    const names = new Set<string>()
    for (const root of roots) {
        root.walkDecls(/^animation(-name)?$/, (declaration) => {
            for (const layer of postcss.list.comma(declaration.value)) {
                const tokens = postcss.list.space(layer)
                if (declaration.prop === 'animation-name' || tokens.some(repeats)) {
                    tokens.forEach((token) => names.add(token))
                }
            }
        })
    }
    return names
}

const sheets = stylesheets(__dirname).map((file) => ({
    name: path.relative(__dirname, file),
    root: postcss.parse(
        compileString(fs.readFileSync(file, 'utf8'), { url: pathToFileURL(file), importer: fileImporter }).css
    ),
}))
const looping = loopingAnimationNames(sheets.map(({ root }) => root))

describe('advent calendar styles', () => {
    test.each(sheets.map((sheet) => [sheet.name, sheet.root]))(
        '%s uses no blend mode, filter or separate iteration count, and its keyframes animate only transform and opacity, read no container unit, and read a var() only when no calendar stylesheet loops them',
        (_, root) => {
            const problems: string[] = []

            root.walkDecls((declaration) => {
                if (FORBIDDEN_PROPERTIES.has(declaration.prop)) {
                    problems.push(`${declaration.prop} on ${(declaration.parent as { selector?: string }).selector}`)
                }
            })

            root.walkAtRules('keyframes', (keyframes: AtRule) => {
                keyframes.walkDecls((declaration) => {
                    if (!COMPOSITED_PROPERTIES.has(declaration.prop)) {
                        problems.push(`@keyframes ${keyframes.params} animates ${declaration.prop}`)
                    }
                    if (CONTAINER_UNIT.test(declaration.value)) {
                        problems.push(`@keyframes ${keyframes.params} reads a container unit`)
                    }
                    if (looping.has(keyframes.params) && declaration.value.includes('var(')) {
                        problems.push(`@keyframes ${keyframes.params} loops and reads a var()`)
                    }
                })
            })

            expect(problems).toEqual([])
        }
    )

    test('the flow stage snow runs at most three animations however many flakes it draws', () => {
        const snow = sheets.find((sheet) => sheet.name === path.join('flow', 'AdventFlowSnow.scss'))
        const animated: string[] = []
        snow?.root.walkDecls(/^animation(-name)?$/, (declaration) => {
            if (declaration.value !== 'none') {
                animated.push((declaration.parent as { selector: string }).selector)
            }
        })
        const container = document.createElement('div')
        container.innerHTML = renderToStaticMarkup(
            createElement(AdventFlowSnow, { stage: createRef<HTMLElement>(), isOpening: false })
        )

        const running = container.querySelectorAll(animated.join(',')).length
        expect([container.querySelectorAll('.AdventFlowSnow__flake').length > 3, running > 0, running <= 3]).toEqual([
            true,
            true,
            true,
        ])
    })

    test('the flow stage column cannot scroll while a door opens', () => {
        const stage = sheets.find((sheet) => sheet.name === path.join('flow', 'AdventFlowStage.scss'))
        const overflow: string[] = []
        stage?.root.walkRules('.AdventFlowStage__track--opening', (rule) => {
            rule.walkDecls('overflow-y', (declaration) => {
                overflow.push(declaration.value)
            })
        })

        expect(overflow).toEqual(['hidden'])
    })
})
