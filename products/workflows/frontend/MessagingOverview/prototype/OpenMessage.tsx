// PROTOTYPE (throwaway): opens a message in its REAL scene. `?open=modal` shows the scene in a large in-place modal,
// `?open=drawer` in a right-side slide-over that keeps the table edge in view, and `?open=tab` is a plain link
// with target="_blank", so a browser peek (Zen Glance, Arc) or a new tab opens it with no custom chrome.
import { BindLogic } from 'kea'
import { router } from 'kea-router'
import { Suspense, createContext, lazy, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'

import { IconExpand45, IconRewindPlay, IconX } from '@posthog/icons'
import { LemonButton, Spinner } from '@posthog/lemon-ui'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { isUUIDLike } from 'lib/utils/guards'
import { addProjectIdIfMissing } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'

import type {
    MessagingMessageApi,
    MessagingOverviewKindEnumApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { codeEmailLogic } from '../../Transactional/code/codeEmailLogic'
import { transactionalEmailLogEntryLogic } from '../../Transactional/log/transactionalEmailLogEntryLogic'
import { MessagingKindIcon } from '../MessagingKindIcon'
import { OpenMode, usePrototypeParams } from './prototypeParams'
import { ReplayJourney } from './replay/ReplayJourney'
import type { JourneyInput } from './replay/replayJourney'

const BroadcastScene = lazy(() =>
    import('../../Broadcasts/BroadcastScene').then((m) => ({ default: m.BroadcastScene }))
)
const WorkflowScene = lazy(() => import('../../Workflows/WorkflowScene').then((m) => ({ default: m.WorkflowScene })))
const CodeEmailScene = lazy(() =>
    import('../../Transactional/code/CodeEmailScene').then((m) => ({ default: m.CodeEmailScene }))
)
const MessageTemplate = lazy(() =>
    import('../../TemplateLibrary/MessageTemplate').then((m) => ({ default: m.MessageTemplate }))
)
const TransactionalEmailLogEntryScene = lazy(() =>
    import('../../Transactional/log/TransactionalEmailLogEntryScene').then((m) => ({
        default: m.TransactionalEmailLogEntryScene,
    }))
)

export type OpenTarget =
    | { view: 'broadcast'; id: string; name: string }
    | { view: 'workflow'; id: string; name: string; kind: MessagingOverviewKindEnumApi }
    | { view: 'code'; id: string; name: string }
    | { view: 'template'; id: string; name: string }
    | { view: 'send'; id: string; name: string; kind: MessagingOverviewKindEnumApi }
    | { view: 'journey'; id: string; name: string; journey: JourneyInput }

export function targetForMessage(
    message: Pick<
        MessagingMessageApi,
        'kind' | 'is_code_send' | 'code_email_id' | 'template_id' | 'workflow_id' | 'name'
    >
): OpenTarget {
    if (message.kind === 'broadcast') {
        return { view: 'broadcast', id: message.workflow_id, name: message.name }
    }
    if (message.is_code_send && message.code_email_id) {
        return { view: 'code', id: message.code_email_id, name: message.name }
    }
    if (message.kind === 'transactional' && message.template_id && isUUIDLike(message.template_id)) {
        return { view: 'template', id: message.template_id, name: message.name }
    }
    return { view: 'workflow', id: message.workflow_id, name: message.name, kind: message.kind }
}

export function targetUrl(target: OpenTarget): string {
    switch (target.view) {
        case 'broadcast':
            return urls.broadcast(target.id)
        case 'code':
            return urls.transactionalCodeEmail(target.id)
        case 'template':
            return urls.transactionalTemplate(target.id)
        case 'send':
            return urls.transactionalEmailLogEntry(target.id)
        case 'journey':
            return target.journey.sample ? urls.messaging() : urls.transactionalEmailLogEntry(target.id)
        default:
            return urls.workflow(target.id, 'workflow')
    }
}

function targetIcon(target: OpenTarget): JSX.Element {
    if (target.view === 'journey') {
        return <IconRewindPlay className="text-lg text-secondary" />
    }
    const kind: MessagingOverviewKindEnumApi =
        target.view === 'broadcast'
            ? 'broadcast'
            : target.view === 'code' || target.view === 'template'
              ? 'transactional'
              : target.kind
    return <MessagingKindIcon kind={kind} isCodeSend={target.view === 'code'} />
}

function RealScene({ target }: { target: OpenTarget }): JSX.Element {
    switch (target.view) {
        case 'broadcast':
            return <BroadcastScene id={target.id} />
        case 'code':
            return (
                <BindLogic logic={codeEmailLogic} props={{ id: target.id }}>
                    <CodeEmailScene />
                </BindLogic>
            )
        case 'template':
            return <MessageTemplate id={target.id} />
        case 'journey':
            return <ReplayJourney input={target.journey} />
        case 'send':
            return (
                <BindLogic logic={transactionalEmailLogEntryLogic} props={{ messageId: target.id }}>
                    <TransactionalEmailLogEntryScene />
                </BindLogic>
            )
        default:
            return <WorkflowScene id={target.id} tab="workflow" />
    }
}

interface OpenMessageContextValue {
    open: (target: OpenTarget) => void
    mode: OpenMode
}

const OpenMessageContext = createContext<OpenMessageContextValue>({ open: () => {}, mode: 'drawer' })

export function useOpenMessage(): OpenMessageContextValue {
    return useContext(OpenMessageContext)
}

/** A real link for `?open=tab`, so the browser (or its peek feature) handles the open. */
export function TargetLink({
    target,
    className,
    children,
}: {
    target: OpenTarget
    className?: string
    children: React.ReactNode
}): JSX.Element {
    const { open, mode } = useOpenMessage()
    const href = addProjectIdIfMissing(targetUrl(target))
    return (
        <LinkPrimitive
            to={href}
            target={mode === 'tab' ? '_blank' : undefined}
            className={className}
            data-row-link
            onClick={(event) => {
                event.stopPropagation()
                if (mode === 'tab' || event.metaKey || event.ctrlKey || event.shiftKey || event.button === 1) {
                    return
                }
                event.preventDefault()
                open(target)
            }}
        >
            {children}
        </LinkPrimitive>
    )
}

/** For a full-row click: the row clicks its own link, so `?open=tab` still goes through a native anchor. */
export function clickRowLink(event: React.MouseEvent<HTMLElement>): void {
    const target = event.target as HTMLElement
    if (target.closest('a,button,input,textarea,[role="button"],[role="combobox"],.LemonInput,.click-outside-block')) {
        return
    }
    const link = event.currentTarget.querySelector<HTMLAnchorElement>('a[data-row-link]')
    link?.click()
}

function Overlay({ target, mode, onClose }: { target: OpenTarget; mode: OpenMode; onClose: () => void }): JSX.Element {
    const [shown, setShown] = useState(false)
    const fullUrl = addProjectIdIfMissing(targetUrl(target))
    useEffect(() => {
        const frame = requestAnimationFrame(() => setShown(true))
        return () => cancelAnimationFrame(frame)
    }, [])
    useEffect(() => {
        const onKey = (event: KeyboardEvent): void => {
            if (event.key === 'Escape' && !document.querySelector('.LemonModal, [role="dialog"][aria-modal="true"]')) {
                onClose()
            }
        }
        window.addEventListener('keydown', onKey)
        return () => window.removeEventListener('keydown', onKey)
    }, [onClose])
    const drawer = mode === 'drawer'

    return (
        <div className="fixed inset-0 z-[1000]" data-attr="prototype-open-message" data-open-mode={mode}>
            <div
                className={`absolute inset-0 bg-black/40 transition-opacity duration-200 motion-reduce:transition-none ${shown ? 'opacity-100' : 'opacity-0'}`}
                onClick={onClose}
                aria-hidden
            />
            <div
                role="dialog"
                aria-label={target.name}
                className={
                    drawer
                        ? `absolute inset-y-0 right-0 flex w-[75vw] min-w-[40rem] max-w-[100vw] flex-col border-l bg-primary shadow-2xl transition-transform duration-300 ease-out motion-reduce:transition-none ${shown ? 'translate-x-0' : 'translate-x-full'}`
                        : `absolute left-1/2 top-[4vh] flex h-[92vh] w-[min(94vw,96rem)] -translate-x-1/2 flex-col overflow-hidden rounded-xl border bg-primary shadow-2xl transition-[opacity,transform] duration-200 motion-reduce:transition-none ${shown ? 'scale-100 opacity-100' : 'scale-[0.98] opacity-0'}`
                }
            >
                <header className="flex shrink-0 items-center gap-2 border-b bg-surface-primary px-3 py-2">
                    {targetIcon(target)}
                    <span className="min-w-0 flex-1 truncate text-sm font-semibold" title={target.name}>
                        {target.name}
                    </span>
                    <LemonButton
                        size="small"
                        type="secondary"
                        icon={<IconExpand45 />}
                        to={fullUrl}
                        data-attr="prototype-open-full-screen"
                    >
                        Open full screen
                    </LemonButton>
                    <LemonButton
                        size="small"
                        icon={<IconX />}
                        onClick={onClose}
                        aria-label="Close"
                        tooltip="Close (Esc)"
                        data-attr="prototype-open-close"
                    />
                </header>
                <div className="@container/main-content relative min-h-0 flex-1 overflow-y-auto px-4 pb-6 pt-4">
                    <Suspense
                        fallback={
                            <div className="flex h-40 items-center justify-center">
                                <Spinner />
                            </div>
                        }
                    >
                        <RealScene key={`${target.view}-${target.id}`} target={target} />
                    </Suspense>
                </div>
            </div>
        </div>
    )
}

let globalOpen: ((target: OpenTarget) => void) | null = null

/** Opens a target from outside React, such as a kea listener, the same way a row click does. */
export function openPrototypeTarget(target: OpenTarget): void {
    globalOpen?.(target)
}

export function OpenMessageProvider({ children }: { children: React.ReactNode }): JSX.Element {
    const { open: mode } = usePrototypeParams()
    const [target, setTarget] = useState<OpenTarget | null>(null)
    // Embedded scenes write their own search params (a tab, a step) onto the current URL. Closing restores the URL
    // the hub had when the message opened, so those params never leak into the hub's filters.
    const snapshot = useRef<{ pathname: string; search: Record<string, any> } | null>(null)

    const modeRef = useRef(mode)
    modeRef.current = mode
    const open = useCallback((next: OpenTarget) => {
        // Callouts, alerts and action buttons have no link of their own, so tab mode opens their page directly.
        if (modeRef.current === 'tab') {
            window.open(addProjectIdIfMissing(targetUrl(next)), '_blank', 'noopener,noreferrer')
            return
        }
        if (!snapshot.current) {
            snapshot.current = {
                pathname: router.values.location.pathname,
                search: { ...router.values.searchParams },
            }
        }
        setTarget(next)
    }, [])
    const close = useCallback(() => {
        setTarget(null)
        const saved = snapshot.current
        snapshot.current = null
        if (saved && router.values.location.pathname === saved.pathname) {
            router.actions.replace(saved.pathname, saved.search, router.values.hashParams)
        }
    }, [])
    const value = useMemo(() => ({ open, mode }), [open, mode])
    useEffect(() => {
        globalOpen = open
        return () => {
            globalOpen = null
        }
    }, [open])

    return (
        <OpenMessageContext.Provider value={value}>
            {children}
            {target && mode !== 'tab' && <Overlay target={target} mode={mode} onClose={close} />}
        </OpenMessageContext.Provider>
    )
}
