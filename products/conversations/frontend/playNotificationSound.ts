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

export function playNotificationSound(): void {
    if (typeof window === 'undefined' || !window.AudioContext) {
        return
    }
    try {
        audioContext = audioContext ?? new window.AudioContext()
        const context = audioContext
        if (context.state === 'running') {
            scheduleTones(context)
            return
        }
        // A browser keeps the context suspended until the person interacts with the page,
        // and resume() can then settle much later. A sound that plays long after its message is misleading.
        const requestedAt = Date.now()
        void context
            .resume()
            .then(() => {
                if (Date.now() - requestedAt <= MAX_RESUME_WAIT_MS) {
                    scheduleTones(context)
                }
            })
            .catch(() => {})
    } catch {
        // Audio is an optional extra on top of the unread badge, so a failure stays silent
    }
}
