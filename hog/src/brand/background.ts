import type { Background } from './draw'

// Asks for the background color (OSC 11), then for the terminal's attributes (DA1). Every terminal
// answers DA1, and answers in order, so once its answer arrives the background answer has come or
// never will. A terminal that never answers OSC 11 so costs one round trip, and no late answer is
// left for the shell to print.
const BACKGROUND_QUERY = '\x1b]11;?\x1b\\\x1b[c'
const BACKGROUND_TIMEOUT_MS = 250

// oxlint-disable-next-line no-control-regex -- the answers start with ESC
const OSC_11_REPLY = /\x1b\]11;rgb:([0-9a-f]{1,4})\/([0-9a-f]{1,4})\/([0-9a-f]{1,4})/i
// oxlint-disable-next-line no-control-regex -- the answers start with ESC
const DA1_REPLY = /\x1b\[\?[0-9;]*c/
// Both answers, whole or still arriving at the end, so what's left is what the person typed.
// oxlint-disable-next-line no-control-regex -- the answers start with ESC
const ANSWERS = /\x1b\]11;[^\x07\x1b]*(?:\x07|\x1b\\|$)|\x1b\[\?[0-9;]*(?:c|$)/g
const CTRL_C = '\x03'

interface BackgroundReply {
    done: boolean
    background: Background | undefined
    typed: string
    interrupted: boolean
}

function channel(hexDigits: string): number {
    return Number.parseInt(hexDigits, 16) / (16 ** hexDigits.length - 1)
}

export function parseBackgroundReply(reply: string): BackgroundReply {
    const match = OSC_11_REPLY.exec(reply)
    const background =
        match?.[1] && match[2] && match[3]
            ? 0.2126 * channel(match[1]) + 0.7152 * channel(match[2]) + 0.0722 * channel(match[3]) < 0.5
                ? 'dark'
                : 'light'
            : undefined
    const typed = reply.replace(ANSWERS, '')
    return { done: DA1_REPLY.test(reply), background, typed, interrupted: typed.includes(CTRL_C) }
}

// Some terminals, such as rxvt and Konsole, set COLORFGBG to "<foreground>;<background>" with ANSI
// color numbers. 7 and 15 are the light grays and white; the other numbers are dark.
export function backgroundFromColorFgBg(value: string | undefined): Background | undefined {
    const last = value?.split(';').at(-1)
    if (last === undefined || !/^\d+$/.test(last)) {
        return undefined
    }
    return ['7', '15'].includes(last) ? 'light' : 'dark'
}

// Reads stdin in raw mode for the answer, then puts stdin back as it was. Keys pressed meanwhile go back
// on stdin for hog's own prompts, and Ctrl-C still interrupts. Keys meant for the shell after hog exits
// are lost: nothing portable hands bytes back to the terminal's input queue.
export async function queryTerminalBackground(colorFgBg: string | undefined): Promise<Background | undefined> {
    const fromEnv = backgroundFromColorFgBg(colorFgBg)
    if (fromEnv) {
        return fromEnv
    }
    const { stdin, stdout } = process
    if (!stdin.isTTY || !stdout.isTTY) {
        return undefined
    }
    return new Promise((resolve) => {
        let reply = ''
        const wasRaw = stdin.isRaw
        const finish = (): void => {
            clearTimeout(timer)
            stdin.off('data', onData)
            stdin.setRawMode(wasRaw)
            stdin.pause()
            const { background, typed, interrupted } = parseBackgroundReply(reply)
            if (interrupted) {
                process.kill(process.pid, 'SIGINT')
                return
            }
            if (typed) {
                stdin.unshift(Buffer.from(typed, 'latin1'))
            }
            resolve(background)
        }
        const onData = (chunk: Buffer): void => {
            reply += chunk.toString('latin1')
            const { done, interrupted } = parseBackgroundReply(reply)
            if (done || interrupted) {
                finish()
            }
        }
        const timer = setTimeout(finish, BACKGROUND_TIMEOUT_MS)
        stdin.setRawMode(true)
        stdin.resume()
        stdin.on('data', onData)
        stdout.write(BACKGROUND_QUERY)
    })
}
