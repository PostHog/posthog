// PROTOTYPE (throwaway): colours and takeaways for the Replay Vision outcome groups.
import { REPLAY_THEMES } from '../prototypeData'

export const THEME_STYLE: Record<string, { color: string; takeaway: string }> = {
    goal: { color: '#10b981', takeaway: 'The message did its job' },
    pricing: { color: '#64748b', takeaway: 'Interested, but price held them back' },
    error: { color: '#ef4444', takeaway: 'A broken page lost them' },
    bounce: { color: '#f59e0b', takeaway: 'The landing page missed' },
}

export const THEMES = REPLAY_THEMES.map((t) => ({ ...t, ...THEME_STYLE[t.id] }))
