import './hogChat.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect } from 'react'

import api from 'lib/api'

import { chatAttachment } from './chatFiles'
import { HogChatComposer } from './HogChatComposer'
import { hogFileContentUrl, hogFileRevision } from './hogFileData'
import { hogFilesLogic } from './hogFilesLogic'
import { hogLogic } from './hogLogic'
import { type HogSection, hogUrl, sectionItems } from './hogSections'

const placeholders: Record<HogSection, string> = {
    tasks: 'Ask about tasks, or start a new one',
    inbox: 'Ask about the inbox',
    files: 'Ask about these files',
    routines: 'Ask for a Scout or a routine',
    mission: 'Tell it how the mission should change',
    facts: 'Tell it something it should know',
    sources: 'Link a dashboard, flag or channel',
    rules: 'Ask which actions need your approval',
    needs: 'Ask, or tell it what to do',
    chat: 'Message this Hog',
}

export function HogSectionComposer({
    project,
    hog,
    section,
    item,
}: {
    project: number
    hog: string
    section: HogSection
    item?: string
}): JSX.Element | null {
    const { state, replying } = useValues(hogLogic({ project, hog }))
    const { location } = useValues(router)
    const revision = hogFileRevision(new URLSearchParams(location.search).get('revision'))
    const fileSelected = section === 'files' && !!item && !item.endsWith('/')
    const filesLogic = hogFilesLogic({ project, hog })
    const { entries: files } = useValues(filesLogic)
    const { requestHogFiles } = useActions(filesLogic)
    useEffect(() => {
        if (fileSelected) {
            requestHogFiles()
        }
    }, [fileSelected, requestHogFiles])
    if (!state || state.archived || section === 'chat') {
        return null
    }
    const entry = item ? sectionItems(state, section).find((row) => row.id === item) : undefined
    let placeholder = placeholders[section]
    let subject: { label: string; text: () => string | Promise<string> } | undefined
    if (fileSelected) {
        placeholder = 'Ask about this file'
        subject = {
            label: item.split('/').at(-1) || item,
            text: async () => {
                const file = files?.find((f) => f.path === item)
                if (!file) {
                    throw new Error('This file is unavailable. Reopen it and try again.')
                }
                return (await chatAttachment(file.path, await api.getResponse(hogFileContentUrl(file, revision)))).text
            },
        }
    } else if (section === 'mission' && !item) {
        subject = { label: 'Mission', text: () => `About this Hog's mission: "${state.topic.mission}"` }
    } else if (entry) {
        const labels: Partial<Record<HogSection, string>> = {
            mission: 'goal',
            facts: 'fact',
            rules: 'rule',
            needs: 'item needing review',
            sources: 'source',
            tasks: 'task',
            routines: 'routine',
            inbox: 'inbox report',
        }
        const label = entry.label
        const fact = section === 'facts' && state.topic.facts.find((row) => row.id === item)
        const source =
            section === 'sources' && state.topic.context_sources.find((row) => row.id === item || row.key === item)
        const suffix = fact ? ` (${fact.provenance.author} · ${fact.provenance.via})` : source ? ` (${source.key})` : ''
        subject = { label, text: () => `About the ${labels[section]} "${label}"${suffix}` }
        const prompts: Partial<Record<HogSection, string>> = {
            mission: "Change the target, or how it's measured",
            facts: 'Correct this, or ask where it came from',
            sources: 'Ask about it, or what to use it for',
            routines: 'Ask to change this routine',
            inbox: 'Discuss this report',
        }
        placeholder = prompts[section] ?? placeholder
        if (section === 'routines' && state.scouts?.some((scout) => scout.id === item)) {
            placeholder = 'Ask to change this Scout'
        }
    }
    return (
        <div className="HogsSectionComposer">
            <HogChatComposer
                key={JSON.stringify([hog, section, item, revision])}
                project={project}
                hog={hog}
                draft=""
                draftScope={[hog, section, item ?? ''].join(':')}
                waiting={replying}
                starters={[]}
                context={subject}
                placeholder={placeholder}
                onSent={() => router.actions.push(hogUrl(hog))}
            />
        </div>
    )
}
