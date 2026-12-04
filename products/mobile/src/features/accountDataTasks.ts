// Each of these modules registers the purge of an account's persisted data when it loads. A route's modules load only
// when its screen first renders, so the root layout imports them here: an account removed before those screens open
// must still lose its data and its scheduled reminders.
import '@/features/chat/aiConsentStore'
import '@/features/chat/chatFeedbackStore'
import '@/features/experiments/hooks'
import '@/features/snooze/hooks'
import '@/features/views/pinPrefsStore'
import '@/features/views/recentStore'
