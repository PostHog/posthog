import type { Meta, StoryObj } from '@storybook/react'
import { useState } from 'react'

import { Textarea } from '@posthog/quill'

import { type Script, type ThemeName, sampleScript } from 'products/today/packages/canvas-player/src/index'

import { TodayWrappedPlayer } from './TodayWrappedPlayer'

// The sample script has no recordings, so nothing ever asks for a clip.
const noClips = (): Promise<Blob> => Promise.reject(new Error('The playground has no voice recordings.'))

function parseScript(source: string): Script | string {
    try {
        const parsed = JSON.parse(source)
        if (!parsed?.intro?.text || !parsed?.outro?.text || !Array.isArray(parsed?.scenes)) {
            return 'A script needs an intro, an outro and a list of scenes.'
        }
        return parsed as Script
    } catch (error) {
        return error instanceof Error ? error.message : 'This is not valid JSON.'
    }
}

/** Edit the script on the left and the player on the right restarts with it. */
function WrappedPlayground({ theme }: { theme: ThemeName }): JSX.Element {
    const [source, setSource] = useState(() => JSON.stringify(sampleScript, null, 2))
    const [script, setScript] = useState<Script>(sampleScript)
    const [problem, setProblem] = useState<string | null>(null)

    const edit = (next: string): void => {
        setSource(next)
        const parsed = parseScript(next)
        if (typeof parsed === 'string') {
            setProblem(parsed)
        } else {
            setProblem(null)
            setScript(parsed)
        }
    }

    return (
        <main data-quill className="flex h-screen gap-4 p-4">
            <div className="flex min-w-0 flex-1 flex-col gap-2">
                <Textarea
                    aria-label="Script"
                    className="flex-1 resize-none font-mono text-xs"
                    spellCheck={false}
                    value={source}
                    onChange={(event) => edit(event.target.value)}
                />
                <p className="m-0 text-xs text-muted-foreground" role="status">
                    {problem
                        ? `Still playing the last valid script. ${problem}`
                        : 'The player restarts on every valid edit.'}
                </p>
            </div>
            <div className="shrink-0">
                <TodayWrappedPlayer
                    script={script}
                    theme={theme}
                    loadClip={noClips}
                    onProgress={() => {}}
                    onCompleted={() => {}}
                    onClose={() => {}}
                    controls
                />
            </div>
        </main>
    )
}

/** The walk as people get it: the poster theme alone on a dark backdrop, playing the invented sample year. */
function WrappedWalk(): JSX.Element {
    return (
        <main
            className="flex h-screen items-center justify-center bg-black"
            // eslint-disable-next-line react/forbid-dom-props
            style={{ '--wrapped-height': '90vh' } as React.CSSProperties}
        >
            <TodayWrappedPlayer
                script={sampleScript}
                theme="poster"
                loadClip={noClips}
                onProgress={() => {}}
                onCompleted={() => {}}
            />
        </main>
    )
}

const meta = {
    title: 'Scenes-App/Today/Wrapped player',
    parameters: {
        layout: 'fullscreen',
        // The picture moves with the clock, so no two snapshots of it would match.
        testOptions: { snapshotBrowsers: [] },
    },
} satisfies Meta

export default meta
type Story = StoryObj<{}>

/** The drawn landscapes, with the vector hedgehog. */
export const Playground: Story = { render: () => <WrappedPlayground theme="nature" /> }

/** The same script as flat brand posters, where the landscape is the chart and one illustrated hedgehog guides. */
export const Poster: Story = { render: () => <WrappedPlayground theme="poster" /> }

/** The finished walk with nothing around it, for showing to other people. */
export const Walk: Story = { render: () => <WrappedWalk /> }
