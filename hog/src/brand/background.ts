import type { Background } from './draw'

// Asks for the background color (OSC 11), then for the terminal's attributes (DA1). Every terminal
// answers DA1, and answers in order, so once its answer arrives the background answer has come or
// never will. A terminal that never answers OSC 11 so costs one round trip, and no late answer is
// left for the shell to print.
export const BACKGROUND_QUERY = '\x1b]11;?\x1b\\\x1b[c'
export const BACKGROUND_TIMEOUT_MS = 250

// oxlint-disable-next-line no-control-regex -- the answers start with ESC
const OSC_11_REPLY = /\x1b\]11;rgb:([0-9a-f]{1,4})\/([0-9a-f]{1,4})\/([0-9a-f]{1,4})/i
// oxlint-disable-next-line no-control-regex -- the answers start with ESC
const DA1_REPLY = /\x1b\[\?[0-9;]*c/

export interface BackgroundReply {
    done: boolean
    background: Background | undefined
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
    return { done: DA1_REPLY.test(reply), background }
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

// Reads stdin in raw mode for the answer, then puts stdin back as it was.
export async function queryTerminalBackground(): Promise<Background | undefined> {
    const fromEnv = backgroundFromColorFgBg(process.env.COLORFGBG)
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
        const finish = (background: Background | undefined): void => {
            clearTimeout(timer)
            stdin.off('data', onData)
            stdin.setRawMode(wasRaw)
            stdin.pause()
            resolve(background)
        }
        const onData = (chunk: Buffer): void => {
            reply += chunk.toString('latin1')
            const parsed = parseBackgroundReply(reply)
            if (parsed.done) {
                finish(parsed.background)
            }
        }
        const timer = setTimeout(() => finish(parseBackgroundReply(reply).background), BACKGROUND_TIMEOUT_MS)
        stdin.setRawMode(true)
        stdin.resume()
        stdin.on('data', onData)
        stdout.write(BACKGROUND_QUERY)
    })
}
