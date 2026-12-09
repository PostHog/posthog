const TONES: { frequencyHz: number; offsetSeconds: number }[] = [
    { frequencyHz: 880, offsetSeconds: 0 },
    { frequencyHz: 1174.66, offsetSeconds: 0.15 },
]
const TONE_DURATION_SECONDS = 0.35
const PEAK_GAIN = 0.2
// A gain ramp cannot start or end at exactly 0, so this stands in for silence
const SILENT_GAIN = 0.0001
const MAX_RESUME_WAIT_MS = 1000

let audioContext: AudioContext | null = null

function scheduleTones(context: AudioContext): void {
    for (const { frequencyHz, offsetSeconds } of TONES) {
        const startAt = context.currentTime + offsetSeconds
        const oscillator = context.createOscillator()
        const gain = context.createGain()
        oscillator.type = 'sine'
        oscillator.frequency.value = frequencyHz
        gain.gain.setValueAtTime(SILENT_GAIN, startAt)
        gain.gain.exponentialRampToValueAtTime(PEAK_GAIN, startAt + 0.02)
        gain.gain.exponentialRampToValueAtTime(SILENT_GAIN, startAt + TONE_DURATION_SECONDS)
        oscillator.connect(gain)
        gain.connect(context.destination)
        oscillator.start(startAt)
        oscillator.stop(startAt + TONE_DURATION_SECONDS)
    }
}

export async function playNotificationSound(): Promise<boolean> {
    if (typeof window === 'undefined' || !window.AudioContext) {
        return false
    }
    try {
        audioContext = audioContext ?? new window.AudioContext()
        const context = audioContext
        if (context.state !== 'running') {
            // A browser keeps the context suspended until the person interacts with the page,
            // so resume() can settle long after the message.
            const resumed = await Promise.race([
                context.resume().then(
                    () => true,
                    () => false
                ),
                new Promise<boolean>((resolve) => setTimeout(() => resolve(false), MAX_RESUME_WAIT_MS)),
            ])
            if (!resumed) {
                return false
            }
        }
        scheduleTones(context)
        return true
    } catch {
        return false
    }
}
