import * as clack from '@clack/prompts'
import { styleText } from 'node:util'

import { type Background, canDrawColors, spinnerFrames, type SpinnerStyle } from '@/brand/draw'

import { EXIT_CANCELLED, HogError } from './errors'

export interface Choice<Value extends string> {
    value: Value
    label: string
    hint?: string
}

export type Validate = (value: string) => string | undefined

export interface Spinner {
    stop(message: string): void
    error(message: string): void
}

export interface Prompts {
    // `help` is a dimmed line under the question that tells the person how to find the answer.
    select<Value extends string>(
        message: string,
        choices: readonly Choice<Value>[],
        options?: { help?: string }
    ): Promise<Value>
    multiselect<Value extends string>(
        message: string,
        choices: readonly Choice<Value>[],
        options?: { help?: string }
    ): Promise<Value[]>
    text(message: string, options?: { initialValue?: string; validate?: Validate; help?: string }): Promise<string>
    password(message: string, options?: { validate?: Validate }): Promise<string>
    confirm(message: string, options?: { initialValue?: boolean }): Promise<boolean>
    note(message: string, title: string): void
    // Async because the frames use the strip's colors, whose last one depends on the background.
    spinner(message: string, style?: SpinnerStyle): Promise<Spinner>
}

export const cancelled = (): HogError => new HogError('cancelled', 'Cancelled.', undefined, EXIT_CANCELLED)

function answer<Value>(value: Value): Exclude<Value, symbol> {
    if (clack.isCancel(value)) {
        throw cancelled()
    }
    return value as Exclude<Value, symbol>
}

const SPINNER_DELAY_MS: Record<SpinnerStyle, number> = { strip: 160, chart: 90 }

export function clackPrompts(colorDepth: number, terminalBackground: () => Promise<Background | undefined>): Prompts {
    return {
        async select<Value extends string>(
            message: string,
            choices: readonly Choice<Value>[],
            { help }: { help?: string } = {}
        ): Promise<Value> {
            const options = choices.map((choice) => ({ ...choice })) as Parameters<
                typeof clack.select<Value>
            >[0]['options']
            const question = help ? `${message}\n${styleText('dim', help)}` : message
            return answer(await clack.select<Value>({ message: question, options }))
        },
        async multiselect<Value extends string>(
            message: string,
            choices: readonly Choice<Value>[],
            { help }: { help?: string } = {}
        ): Promise<Value[]> {
            const options = choices.map((choice) => ({ ...choice })) as Parameters<
                typeof clack.multiselect<Value>
            >[0]['options']
            const question = help ? `${message}\n${styleText('dim', help)}` : message
            const picked = answer(
                await clack.multiselect<Value>({
                    message: question,
                    options,
                    required: false,
                })
            )
            return choices.map((choice) => choice.value).filter((value) => picked.includes(value))
        },
        async text(message, options = {}) {
            const validate = options.validate
            return answer(
                await clack.text({
                    message: options.help ? `${message}\n${styleText('dim', options.help)}` : message,
                    initialValue: options.initialValue,
                    validate: validate ? (value) => validate(value ?? '') : undefined,
                })
            )
        },
        async password(message, options = {}) {
            const validate = options.validate
            return answer(
                await clack.password({ message, validate: validate ? (value) => validate(value ?? '') : undefined })
            )
        },
        async confirm(message, options = {}) {
            return answer(await clack.confirm({ message, initialValue: options.initialValue ?? true }))
        },
        note(message, title) {
            clack.note(message, title)
        },
        async spinner(message, style = 'strip') {
            const spin = canDrawColors(colorDepth)
                ? clack.spinner({
                      frames: spinnerFrames(style, colorDepth, await terminalBackground()),
                      delay: SPINNER_DELAY_MS[style],
                      // The frames carry their own colors.
                      styleFrame: (frame) => frame,
                  })
                : clack.spinner()
            spin.start(message)
            return { stop: (text) => spin.stop(text), error: (text) => spin.error(text) }
        },
    }
}
