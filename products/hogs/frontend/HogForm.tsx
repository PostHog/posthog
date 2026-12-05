import './hogForm.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { type KeyboardEvent, useEffect, useRef, useState } from 'react'

import { IconChevronRight, IconShuffle } from '@posthog/icons'
import {
    Button,
    Heading,
    InputGroup,
    InputGroupAddon,
    InputGroupInput,
    InputGroupText,
    Item,
    ItemActions,
    ItemContent,
    ItemDescription,
    ItemGroup,
    ItemMedia,
    ItemTitle,
    Kbd,
    Text,
} from '@posthog/quill'

import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { hogsV1ModelsChoose } from './generated/api'
import { HogBillingEnumApi, type HogCommandEnvelopeApi } from './generated/api.schemas'
import { type BudgetDraft, draftWeeklyUsd } from './hogBudget'
import { HogBudgetPicker } from './HogBudgetPicker'
import { HogComposerFrame } from './HogComposerFrame'
import { hogModelCatalogLogic } from './hogModelCatalogLogic'
import { HogModelChoice, type HogModelSelection, useResolvedHogModel } from './HogModelChoice'
import { HogPortrait, hogColors, portraitSlugs } from './HogPortrait'
import { HOG_NAME_MAX_LENGTH } from './hogSections'
import { failureMessage, submitCommand } from './replica'

const missions = [
    {
        look: 'astronaut',
        name: 'Onboarding',
        mission: 'Own onboarding. Watch where new users drop off and keep activation going up.',
    },
    {
        look: 'crown',
        name: 'Upgrades',
        mission: 'Own the path to paid. Watch pricing and checkout, and fix what stops people from upgrading.',
    },
    {
        look: 'scientist',
        name: 'Retention',
        mission: 'Own retention. Notice when users stop coming back, find out why, and fix it.',
    },
] as const

interface FormProps {
    project: number
    onSaved: (id: string) => void
}

interface NewHogDraft {
    name: string
    mission: string
    look: string
}

function randomLook(except?: string): string {
    const choices = portraitSlugs.filter((slug) => slug !== except)
    return choices[Math.floor(Math.random() * choices.length)]
}

function draftKey(project: number): string {
    return `hogs.newHogDraft.${project}`
}

function readDraft(project: number): NewHogDraft {
    const empty = { name: '', mission: '', look: randomLook() }
    try {
        const saved: unknown = JSON.parse(sessionStorage.getItem(draftKey(project)) ?? 'null')
        if (saved && typeof saved === 'object' && 'mission' in saved && 'name' in saved) {
            const look = 'look' in saved && portraitSlugs.includes(String(saved.look)) ? String(saved.look) : empty.look
            return { name: String(saved.name), mission: String(saved.mission), look }
        }
    } catch {
        return empty
    }
    return empty
}

function writeDraft(project: number, draft: NewHogDraft): void {
    try {
        if (draft.mission.trim() || draft.name.trim()) {
            sessionStorage.setItem(draftKey(project), JSON.stringify(draft))
        } else {
            sessionStorage.removeItem(draftKey(project))
        }
    } catch {
        return
    }
}

function titleFromMission(mission: string): string {
    return mission
        .trim()
        .split('\n')[0]
        .split(/\s+/)
        .slice(0, 6)
        .join(' ')
        .replace(/[.,;:?!]+$/, '')
        .slice(0, HOG_NAME_MAX_LENGTH)
}

function closesForm(event: KeyboardEvent<HTMLDivElement>): boolean {
    const target = event.target as HTMLElement
    const insideForm = event.currentTarget.contains(target)
    const opensPopup = target.getAttribute('aria-expanded') === 'true'
    return event.key === 'Escape' && insideForm && !opensPopup && !event.defaultPrevented
}

function MissionIdeas({ onPick }: { onPick: (idea: (typeof missions)[number]) => void }): JSX.Element {
    return (
        <section className="HogsSend__ideas" aria-label="Mission ideas">
            <Text size="sm" variant="muted" weight="medium">
                Or pick a mission to start from
            </Text>
            <ItemGroup combined>
                {missions.map((idea) => (
                    <Item
                        key={idea.name}
                        variant="outline"
                        render={<button type="button" onClick={() => onPick(idea)} />}
                    >
                        <ItemMedia variant="image">
                            <HogPortrait topic={{ id: idea.look, icon: { hedgehog: idea.look } }} size={36} />
                        </ItemMedia>
                        <ItemContent>
                            <ItemTitle>{idea.name}</ItemTitle>
                            <ItemDescription>{idea.mission}</ItemDescription>
                        </ItemContent>
                        <ItemActions>
                            <IconChevronRight className="text-muted-foreground size-4" />
                        </ItemActions>
                    </Item>
                ))}
            </ItemGroup>
        </section>
    )
}

export function FirstHog(props: FormProps): JSX.Element {
    return <HogForm {...props} welcome />
}

export function HogForm({
    project,
    onSaved,
    welcome = false,
    onCancel = () => router.actions.push(urls.hogs()),
}: FormProps & { welcome?: boolean; onCancel?: () => void }): JSX.Element {
    const missionField = useRef<HTMLTextAreaElement>(null)
    useEffect(() => {
        missionField.current?.focus()
    }, [])
    const [draft, setDraftState] = useState<NewHogDraft>(() => readDraft(project))
    const { name, mission, look } = draft
    const updateDraft = (change: Partial<NewHogDraft>): void => {
        setDraftState((current) => {
            const next = { ...current, ...change }
            writeDraft(project, next)
            return next
        })
    }
    const [saving, setSaving] = useState(false)
    const [error, setError] = useState('')
    const [choice, setChoice] = useState<HogModelSelection>({ model: null, effort: null })
    const [budget, setBudget] = useState<BudgetDraft>({ limited: false, amount: '' })
    const [budgetOpen, setBudgetOpen] = useState(false)
    const weeklyUsd = draftWeeklyUsd(budget)
    const catalogLogic = hogModelCatalogLogic({ project })
    const { catalog, catalogError } = useValues(catalogLogic)
    const { loadHogModelCatalog } = useActions(catalogLogic)
    const models = catalog ?? undefined
    const resolved = useResolvedHogModel(models, choice)
    const pickModel = Boolean(models) && (!resolved.isDefault || !resolved.defaultAvailable)
    const suggestedName = titleFromMission(mission)
    const pending = useRef<{
        input: string
        create: HogCommandEnvelopeApi
        icon: HogCommandEnvelopeApi
        chat: HogCommandEnvelopeApi | null
    } | null>(null)
    const busy = useRef(false)
    const send = async (): Promise<void> => {
        if (busy.current || !mission.trim()) {
            return
        }
        if (weeklyUsd === undefined) {
            setBudgetOpen(true)
            return
        }
        busy.current = true
        setSaving(true)
        setError('')
        const title = name.trim() || suggestedName || 'New Hog'
        const model = pickModel ? { model: resolved.model, effort: resolved.effort } : null
        const input = JSON.stringify([project, title, mission.trim(), look, model, weeklyUsd])
        if (pending.current?.input !== input) {
            const topic = crypto.randomUUID()
            pending.current = {
                input,
                create: {
                    id: crypto.randomUUID(),
                    topic,
                    command: {
                        kind: model ? 'CreateTopicWithoutSort' : 'CreateTopic',
                        name: title,
                        mission: mission.trim(),
                        weekly_usd: weeklyUsd,
                    },
                },
                icon: {
                    id: crypto.randomUUID(),
                    topic,
                    command: {
                        kind: 'SetTopicIcon',
                        icon: { hedgehog: look, color: hogColors[portraitSlugs.indexOf(look) % hogColors.length] },
                    },
                },
                chat: model
                    ? {
                          id: crypto.randomUUID(),
                          topic,
                          command: {
                              kind: 'Chat',
                              text: mission.trim(),
                              message_id: crypto.randomUUID(),
                              task_id: crypto.randomUUID(),
                          },
                      }
                    : null,
            }
        }
        try {
            const { create, icon, chat } = pending.current
            await submitCommand(project, create)
            await submitCommand(project, icon)
            if (model && chat) {
                await hogsV1ModelsChoose(String(project), create.topic, {
                    ...model,
                    billing: HogBillingEnumApi.PosthogGateway,
                })
                await submitCommand(project, chat)
            }
            pending.current = null
            writeDraft(project, { name: '', mission: '', look: randomLook() })
            onSaved(create.topic)
        } catch (failure) {
            setError(failureMessage(failure, 'Could not create your Hog. Try again.'))
            busy.current = false
            setSaving(false)
        }
    }
    return (
        <div
            className="HogsSend"
            onKeyDown={(event) => {
                if (!welcome && closesForm(event) && !busy.current) {
                    event.preventDefault()
                    onCancel()
                }
            }}
        >
            <header className="HogsSend__hero">
                <div className="HogsSend__hog">
                    <HogPortrait topic={{ id: look, icon: { hedgehog: look } }} size={96} />
                    <Button
                        className="HogsSend__shuffle"
                        variant="outline"
                        size="icon-sm"
                        aria-label="Try another look"
                        disabled={saving}
                        onClick={() => updateDraft({ look: randomLook(look) })}
                    >
                        <IconShuffle />
                    </Button>
                </div>
                <div className="HogsSend__copy">
                    <Heading size="xl">
                        {welcome ? 'Send your first Hog on a mission' : 'Send a Hog on a mission'}
                    </Heading>
                    <Text size="sm" variant="muted">
                        Tell it what you want to get done. It plans the first steps, works with your PostHog data and
                        tools, and asks you when it needs a decision.
                    </Text>
                    <InputGroup className="HogsSend__name">
                        <InputGroupAddon>
                            <InputGroupText>Name</InputGroupText>
                        </InputGroupAddon>
                        <InputGroupInput
                            aria-label="Hog name (optional)"
                            placeholder={suggestedName || 'Optional'}
                            maxLength={HOG_NAME_MAX_LENGTH}
                            value={name}
                            disabled={saving}
                            onChange={(e) => updateDraft({ name: e.target.value })}
                        />
                    </InputGroup>
                </div>
            </header>
            <HogComposerFrame
                value={mission}
                onChange={(value) => updateDraft({ mission: value.slice(0, 32000) })}
                onSubmit={() => void send()}
                placeholder="What do you want to get done?"
                label="Mission"
                busy={saving}
                submitLabel="Send Hog"
                sendAttr="hogs-create"
                textAreaRef={missionField}
                meta={
                    <>
                        <HogModelChoice
                            models={models}
                            error={catalogError ?? undefined}
                            onRetry={loadHogModelCatalog}
                            value={choice}
                            onChange={setChoice}
                        />
                        <HogBudgetPicker
                            draft={budget}
                            open={budgetOpen}
                            disabled={saving}
                            onOpenChange={setBudgetOpen}
                            onChange={setBudget}
                        />
                    </>
                }
                actions={
                    welcome ? undefined : (
                        <Button size="sm" disabled={saving} onClick={onCancel}>
                            <Kbd>Esc</Kbd> Cancel
                        </Button>
                    )
                }
            />
            {error && (
                <Text role="alert" size="sm" variant="destructive" className="HogsSend__error">
                    {error}
                </Text>
            )}
            <MissionIdeas
                onPick={(idea) => {
                    updateDraft({ name: idea.name, mission: idea.mission, look: idea.look })
                    missionField.current?.focus()
                }}
            />
            {welcome && (
                <Text size="xs" variant="muted" className="HogsSend__connections">
                    Hogs work from what you connect to PostHog.{' '}
                    <Link to={urls.settings('mcp-servers', 'mcp-servers-manage')}>See connections</Link>
                </Text>
            )}
        </div>
    )
}
