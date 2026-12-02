import clsx from 'clsx'
import { useValues } from 'kea'
import { MutableRefObject, ReactNode, useEffect, useRef, useState } from 'react'

import { IconBrowser } from '@posthog/icons'
import { Link, Spinner } from '@posthog/lemon-ui'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { NewSurvey, SurveyTheme } from 'scenes/surveys/constants'
import { THEME_CARD_INTERACTION, ThemePreviewCard } from 'scenes/surveys/wizard/SurveyThemeSelector'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { Survey, SurveyAppearance, SurveyType } from '~/types'

import {
    siteSnapshotUrlCondition,
    surveySiteSnapshotLogic,
} from 'products/surveys/frontend/draftReview/surveySiteSnapshotLogic'
import type { SiteSnapshotApi } from 'products/surveys/frontend/generated/api.schemas'
import {
    SiteThemeCardState,
    SiteThemeOutcome,
    reportSiteThemeCardViewed,
    reportSiteThemeLoaded,
    reportSiteThemeReplayLinkClicked,
    reportSiteThemeRequested,
} from 'products/surveys/frontend/surveyUsage'

import { siteTheme } from './siteTheme'

const SURVEY_TYPES_ON_SITE = [SurveyType.Popover, SurveyType.Widget]

const SLOW_RENDER_SECONDS = 30

const UNREADABLE_COPY = "Couldn't read your site's colors. Try a preset."

const UNSUGGESTED_COPY: Record<Exclude<SiteThemeOutcome, 'suggested'>, string> = {
    no_recording: 'Needs a recording of your site from the last 4 weeks. Try a preset.',
    replay_off: 'Needs session replay turned on. Try a preset.',
    page_urls_restricted: 'Needs access to page URLs. Try a preset.',
    recording_restricted: 'Needs access to session recordings. Try a preset.',
    rate_limited: 'Too many requests this hour. Try again later or pick a preset.',
    render_failed: UNREADABLE_COPY,
    unreadable: UNREADABLE_COPY,
    gave_up: UNREADABLE_COPY,
}

function readingCopy(siteSnapshot: SiteSnapshotApi | null, elapsedSeconds: number): string {
    if (elapsedSeconds >= SLOW_RENDER_SECONDS) {
        return 'Taking longer than usual'
    }
    return siteSnapshot ? "Reading your site's colors" : 'Finding a recent visit'
}

function siteThemeOutcome(siteSnapshot: SiteSnapshotApi | null, gaveUp: boolean): SiteThemeOutcome | null {
    if (siteSnapshot?.status === 'unavailable') {
        return siteSnapshot.unavailable_reason ?? 'no_recording'
    }
    if (siteSnapshot?.site_style) {
        return 'suggested'
    }
    if (gaveUp) {
        return 'gave_up'
    }
    return siteSnapshot?.status === 'ready' ? 'unreadable' : null
}

function useElapsedSeconds(running: boolean): number {
    const [startedAt] = useState(Date.now)
    const [now, setNow] = useState(startedAt)
    useEffect(() => {
        if (!running) {
            return
        }
        const id = setInterval(() => setNow(Date.now()), 1000)
        return () => clearInterval(id)
    }, [running])
    return Math.floor((now - startedAt) / 1000)
}

function isSaved(survey: Survey | NewSurvey): survey is Survey {
    return survey.id !== 'new'
}

interface SiteThemeCardProps {
    survey: Survey
    appearance: SurveyAppearance
    onSelectTheme: (theme: SurveyTheme) => void
    disabled?: boolean
}

function SiteCard({
    description,
    elapsedSeconds,
    onClick,
    loading,
    disabled,
    focusOnMount,
    children,
}: {
    description: string
    elapsedSeconds?: number
    onClick?: () => void
    loading?: boolean
    disabled?: boolean
    focusOnMount?: boolean
    children?: ReactNode
}): JSX.Element {
    const ref = useRef<HTMLButtonElement & HTMLDivElement>(null)
    useEffect(() => {
        if (focusOnMount) {
            ref.current?.focus()
        }
    }, [focusOnMount])

    const className = clsx(
        'flex flex-col rounded-lg border-2 border-dashed border-border bg-bg-light p-2 text-left',
        THEME_CARD_INTERACTION,
        onClick && !disabled && 'hover:border-primary/50',
        disabled && 'cursor-not-allowed opacity-50'
    )
    const body = (
        <>
            <div className="mb-1.5 flex h-14 w-full items-center justify-center rounded border text-2xl text-secondary">
                {loading ? <Spinner /> : <IconBrowser />}
                {elapsedSeconds !== undefined && (
                    <span aria-hidden translate="no" className="ml-2 text-xs tabular-nums">
                        {`${elapsedSeconds}s`}
                    </span>
                )}
            </div>
            <span className="text-sm font-medium">Match my site</span>
            <span className="text-xs text-muted" role={onClick ? undefined : 'status'}>
                {description}
            </span>
            {children}
        </>
    )
    return onClick ? (
        <button ref={ref} type="button" onClick={onClick} disabled={disabled} className={className}>
            {body}
        </button>
    ) : (
        <div ref={ref} tabIndex={-1} className={className}>
            {body}
        </div>
    )
}

function LoadedSiteThemeCard({
    survey,
    appearance,
    onSelectTheme,
    disabled,
    focusInside,
}: SiteThemeCardProps & { focusInside: MutableRefObject<boolean> }): JSX.Element {
    const ownsFocus = focusInside.current
    const { siteSnapshot, gaveUp } = useValues(
        surveySiteSnapshotLogic({
            surveyId: survey.id,
            device: 'desktop',
            urlCondition: siteSnapshotUrlCondition(survey.conditions),
            target: {
                url: survey.conditions?.url ?? '',
                url_match_type: survey.conditions?.urlMatchType,
            },
        })
    )

    const outcome = siteThemeOutcome(siteSnapshot, gaveUp)
    const elapsedSeconds = useElapsedSeconds(outcome === null)
    useEffect(() => {
        if (outcome) {
            reportSiteThemeLoaded(survey.id, outcome)
        }
    }, [survey.id, outcome])

    if (!siteSnapshot?.site_style) {
        return outcome && outcome !== 'suggested' ? (
            <SiteCard description={UNSUGGESTED_COPY[outcome]} focusOnMount={ownsFocus} />
        ) : (
            <SiteCard
                description={readingCopy(siteSnapshot, elapsedSeconds)}
                elapsedSeconds={elapsedSeconds}
                loading
                focusOnMount={ownsFocus}
            />
        )
    }
    const theme = siteTheme(siteSnapshot.site_style)
    return (
        <ThemePreviewCard
            theme={theme}
            isSelected={
                appearance.backgroundColor === theme.appearance.backgroundColor &&
                appearance.submitButtonColor === theme.appearance.submitButtonColor
            }
            onClick={() => onSelectTheme(theme)}
            disabled={disabled}
            autoFocus={ownsFocus}
        />
    )
}

function SiteThemeCard(props: SiteThemeCardProps): JSX.Element {
    const [requested, setRequested] = useState(false)
    const focusInside = useRef(false)
    const { currentTeam } = useValues(teamLogic)
    const state: SiteThemeCardState = !SURVEY_TYPES_ON_SITE.includes(props.survey.type)
        ? 'not_on_site'
        : currentTeam?.session_recording_opt_in
          ? 'available'
          : 'replay_off'
    useEffect(() => {
        reportSiteThemeCardViewed(props.survey.id, state)
    }, [props.survey.id, state])

    if (state === 'not_on_site') {
        return <SiteCard description="Only for surveys shown on your website" />
    }
    if (state === 'replay_off') {
        return (
            <SiteCard description="Uses session replay to read your site.">
                <Link
                    to={urls.settings('environment-replay', 'replay')}
                    target="_blank"
                    className="text-xs"
                    onClickCapture={() => reportSiteThemeReplayLinkClicked(props.survey.id)}
                    onAuxClick={(event) => event.button === 1 && reportSiteThemeReplayLinkClicked(props.survey.id)}
                >
                    Turn on session replay
                </Link>
            </SiteCard>
        )
    }
    return (
        // The card swaps elements as it loads. Focus follows it only while it is inside the card, and removing the
        // focused element fires no blur, so the flag still holds when the next element mounts.
        <div
            className="grid"
            onFocus={() => (focusInside.current = true)}
            onBlur={(event) => (focusInside.current = event.currentTarget.contains(event.relatedTarget))}
        >
            {requested ? (
                <LoadedSiteThemeCard
                    key={siteSnapshotUrlCondition(props.survey.conditions)}
                    {...props}
                    focusInside={focusInside}
                />
            ) : (
                <SiteCard
                    description="Use your site's colors"
                    onClick={() => {
                        reportSiteThemeRequested(props.survey.id)
                        setRequested(true)
                    }}
                    disabled={props.disabled}
                />
            )}
        </div>
    )
}

/** The "Match my site" theme card, or null where it does not apply, so the theme grid can count its cards. */
export function useSiteThemeCard({
    survey,
    ...props
}: Omit<SiteThemeCardProps, 'survey'> & { survey: Survey | NewSurvey }): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)
    return featureFlags[FEATURE_FLAGS.SURVEYS_MATCH_MY_SITE] && isSaved(survey) ? (
        <SiteThemeCard survey={survey} {...props} />
    ) : null
}
