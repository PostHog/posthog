# ElevenLabs egress

## Identity

ElevenLabs meters concurrency and character credits per workspace, and an instance holds a single API key.
The whole instance draws from one budget under the key `elevenlabs:account:default`.

## Budget

ElevenLabs publishes a concurrency limit by plan, not a request rate, and bills text to speech per character.
A sliding-window rate budget cannot model concurrency, and the running process cannot tell which plan its key is on, so the budget is an operator ceiling on spend, read from settings at acquire time:

- `ELEVENLABS_EGRESS_PER_MINUTE_BUDGET` (default 120) smooths a burst of concurrent callers.
- `ELEVENLABS_EGRESS_HOURLY_BUDGET` (default 1,500) caps what a runaway caller can spend before anyone notices.

One request is one narration line of at most two short lines of text, so a request count bounds the characters billed.
A caller with longer text needs a budget that counts characters before it uses this domain.

## Lanes and callers

The default reserve ladder applies, and `elevenlabs_request` defaults to `BATCH`.
The Today Wrapped voiceover (`products/today/backend/logic/wrapped/voiceover.py`, source `today_wrapped`) synthesizes one clip per narration line on `BATCH`, from a Temporal activity that no person waits on.
Nothing in this domain runs `CRITICAL`, because every caller can do without the audio.
A denied call raises `ElevenLabsEgressBudgetExhausted`, and the caller drops the voiceover.

## Rate-limit headers

ElevenLabs documents `current-concurrent-requests` and `maximum-concurrent-requests` response headers.
They report concurrency, not the headroom of a rate budget, so the domain has no header parser and its gauges stay empty.
The vendor pages cited below state no HTTP status for a call over the concurrency limit, so that status is unverified and the caller treats every non-200 answer as a failed clip.

## Auth

`ELEVENLABS_API_KEY` authenticates every call in the `xi-api-key` header.
An instance without one makes no request at all: `synthesize_with_timestamps` raises `ElevenLabsNotConfigured`.

## Typed client

Callers use `client.py` rather than `elevenlabs_request`.
`synthesize_with_timestamps(text, voice_id=..., model_id=..., source=...)` returns a `SpeechClip` with the MP3 bytes and the clip's duration, which is the end time of the last character in the response's alignment.
It raises `ElevenLabsSpeechFailed` when ElevenLabs answers with anything but a usable clip.
Only `POST /v1/text-to-speech/{voice_id}/with-timestamps` is wired up.

## Sources

- [Models](https://elevenlabs.io/docs/overview/models): concurrency limits by plan, and the `current-concurrent-requests` and `maximum-concurrent-requests` response headers.
- [Create speech with timing](https://elevenlabs.io/docs/api-reference/text-to-speech/convert-with-timestamps): the request body, the `output_format` values, and the `audio_base64` and `alignment` response fields.
- [Authentication](https://elevenlabs.io/docs/api-reference/authentication): the `xi-api-key` header.
- [API introduction](https://elevenlabs.io/docs/api-reference/introduction): the `character-cost` response header, which reports the characters billed per generation.
