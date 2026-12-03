import { Scanner } from '@tailwindcss/oxide'
import { build } from 'esbuild'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { compile } from 'tailwindcss'

import { installNotebookRefresh } from './notebook-refresh.mjs'
import { runtime } from './runtime.mjs'

// The platform contract (pinned dependencies, CSP, size limits) is shared with
// the Python validator and the artifact origin via manifest.json — edit it
// there, never inline here.
const contract = JSON.parse(readFileSync(new URL('./manifest.json', import.meta.url), 'utf8'))
const admitted = Object.fromEntries(
    Object.entries(contract.dependencies).map(([name, entry]) => [name, [entry.version, entry.url]])
)
const runtimeImports = contract.runtimeImports
const csp = contract.csp
// Platform-provided, so it is inlined here rather than admitted as a pinned
// dependency; the preview sandbox serves the same source from a blob.
const canvasSdkSpecifier = '@posthog/canvas-sdk'
const canvasSdkModule = readFileSync(new URL('./canvas-sdk.mjs', import.meta.url), 'utf8')
const builderDirectory = path.dirname(fileURLToPath(import.meta.url))
const builderRequire = createRequire(import.meta.url)
const htmlTag = /<(script|link)\b(?:[^>"']|"[^"]*"|'[^']*')*>/gi
const htmlAttribute = /([a-zA-Z][\w-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')/g
const forbiddenHtml = /(?:src|href)\s*=\s*["']\s*(javascript|data:text\/html|vbscript)/i
const extensions = ['', '.ts', '.tsx', '.js', '.jsx', '.css', '.json', '.svg', '.txt']
const runtimePath = 'assets/canvas-runtime.js'
const notebookFrameKeyPrefix = '__posthog_notebook_frame__:'
// Notebook source remains arbitrary JavaScript, and its separate AI review is advisory.
// The cross-origin sandbox, CSP, host authorization, and frame allow-list are
// load-bearing controls. Navigation interception is defense in depth: the Navigation
// API covers Chromium, while click, submit, and window.open guards reduce accidental
// navigation in other browsers.
function installNotebookAppRuntime(port, allowedFrames, stateSet, loadFrame) {
    const inputs = new Map()
    const pendingInputs = new Map()
    const inputListeners = new Map()
    const frameListeners = new Map()
    const loadingListeners = new Map()
    let pending = new Set()
    let available = new Set()
    let initialized = false
    const waitingFrameReads = new Set()
    const fallbackControls = new Map()
    const frameReadQueue = []
    let activeFrameReads = 0
    let form

    function drainFrameReads() {
        while (activeFrameReads < 4 && frameReadQueue.length) {
            frameReadQueue.shift()()
        }
    }

    function wakeFrameReads() {
        const waiting = Array.from(waitingFrameReads)
        waitingFrameReads.clear()
        for (const schedule of waiting) {
            schedule()
        }
        drainFrameReads()
    }

    function readFrame(name, options, current) {
        if (typeof name !== 'string' || !allowedFrames.has(name)) {
            throw new Error('Notebook dataframe is not available')
        }
        return new Promise((resolve, reject) => {
            const schedule = () => {
                if (!current()) {
                    resolve(undefined)
                    return
                }
                if (!initialized || (pending.has(name) && !available.has(name))) {
                    waitingFrameReads.add(schedule)
                    return
                }
                if (activeFrameReads >= 4) {
                    frameReadQueue.push(schedule)
                    return
                }
                ++activeFrameReads
                loadFrame(name, options)
                    .then(resolve, reject)
                    .finally(() => {
                        --activeFrameReads
                        drainFrameReads()
                    })
            }
            schedule()
        })
    }

    function subscribe(listeners, name, fn) {
        const callbacks = listeners.get(name) ?? new Set()
        listeners.set(name, callbacks)
        callbacks.add(fn)
        return () => {
            callbacks.delete(fn)
            if (!callbacks.size) {
                listeners.delete(name)
            }
        }
    }

    function notifyInput(name) {
        updateControl(name)
        const value = pendingInputs.has(name) ? pendingInputs.get(name).value : inputs.get(name)?.value
        inputListeners.get(name)?.forEach((listener) => listener(value))
    }

    async function setInput(name, value) {
        if (!inputs.has(name)) {
            throw new Error('This input is unavailable for this canvas')
        }
        const edit = { value }
        pendingInputs.set(name, edit)
        notifyInput(name)
        try {
            const result = await stateSet('__posthog_notebook_input__:' + name, value, { scope: 'user' })
            if (inputs.has(name)) {
                inputs.set(name, { ...inputs.get(name), value: result ? result.value : value })
            }
        } finally {
            if (pendingInputs.get(name) === edit) {
                pendingInputs.delete(name)
                if (JSON.stringify(inputs.get(name)?.value) !== JSON.stringify(value)) {
                    notifyInput(name)
                }
            }
        }
    }

    function updateControl(name) {
        const input = inputs.has(name) ? { ...inputs.get(name), ...pendingInputs.get(name) } : undefined
        let control = fallbackControls.get(name)
        if (!input?.label || inputListeners.has(name)) {
            control?.label.remove()
            fallbackControls.delete(name)
            if (!fallbackControls.size) {
                form?.remove()
                form = undefined
            }
            return
        }
        if (!control) {
            if (!form) {
                form = document.createElement('div')
                form.setAttribute('role', 'group')
                form.setAttribute('aria-label', 'App controls')
                form.style.cssText = 'display:flex;flex-wrap:wrap;gap:1rem;padding:1rem;font:inherit'
                document.body.prepend(form)
            }
            const label = document.createElement('label')
            label.textContent = input.label + ' '
            const field = document.createElement(['select', 'query_select'].includes(input.kind) ? 'select' : 'input')
            if (field.tagName === 'SELECT') {
                field.multiple = input.type === 'list'
            } else {
                field.type =
                    input.kind === 'slider'
                        ? 'range'
                        : ({ number: 'number', boolean: 'checkbox', date: 'date' }[input.type] ?? 'text')
                if (field.type === 'range') {
                    field.min = input.min ?? 0
                    field.max = input.max ?? 100
                    field.step = input.step ?? 1
                }
            }
            field.addEventListener('change', () => {
                let value = field.value
                if (input.type === 'boolean') {
                    value = field.type === 'checkbox' ? field.checked : value === 'true'
                }
                if (input.type === 'number') {
                    value = value === '' ? null : Number(value)
                }
                if (input.type === 'date' && value === '') {
                    value = null
                }
                if (input.type === 'list') {
                    if (field.multiple) {
                        value = Array.from(field.selectedOptions, (option) => option.value)
                    } else {
                        try {
                            value = JSON.parse(value)
                            if (!Array.isArray(value) || !value.every((item) => typeof item === 'string')) {
                                throw new Error('Enter a JSON array of strings, such as ["London", "Berlin"].')
                            }
                        } catch {
                            field.setCustomValidity('Enter a JSON array of strings, such as ["London", "Berlin"].')
                            field.reportValidity()
                            return
                        }
                    }
                }
                field.setCustomValidity('')
                setInput(name, value).catch((error) => field.setCustomValidity(error.message))
            })
            const status = document.createElement('span')
            status.setAttribute('role', 'status')
            const clear = document.createElement('button')
            clear.type = 'button'
            clear.textContent = 'Clear selection'
            clear.addEventListener('click', () => {
                setInput(name, input.type === 'list' ? [] : null).catch((error) =>
                    field.setCustomValidity(error.message)
                )
            })
            label.append(field, status, clear)
            form.append(label)
            control = { field, label, status, clear }
            fallbackControls.set(name, control)
        }
        const { field } = control
        if (field.tagName === 'SELECT') {
            const options = input.options ?? []
            const values = Array.isArray(input.value) ? input.value : input.value == null ? [] : [String(input.value)]
            const missing = values.filter((value) => !options.includes(value))
            const displayed = [...options, ...missing]
            if (
                JSON.stringify(Array.from(field.options, (option) => [option.value, option.disabled])) !==
                JSON.stringify(displayed.map((value) => [value, missing.includes(value)]))
            ) {
                field.replaceChildren(
                    ...displayed.map((value) => {
                        const option = new Option(missing.includes(value) ? value + ' (unavailable)' : value, value)
                        option.disabled = missing.includes(value)
                        return option
                    })
                )
            }
            control.status.textContent = missing.length ? 'Selection is outside the available choices. ' : ''
            control.clear.hidden = !missing.length
        } else {
            control.clear.hidden = true
        }
        if (field.type === 'checkbox') {
            field.checked = input.value === true
        } else if (field.multiple) {
            for (const option of field.options) {
                option.selected = input.value?.includes(option.value) ?? false
            }
        } else {
            const value = Array.isArray(input.value) ? JSON.stringify(input.value) : String(input.value ?? '')
            if (field.value !== value) {
                field.value = value
            }
        }
    }

    function watchInput(name, listener) {
        const remove = subscribe(inputListeners, name, listener)
        updateControl(name)
        listener(pendingInputs.has(name) ? pendingInputs.get(name).value : inputs.get(name)?.value)
        return () => {
            remove()
            updateControl(name)
        }
    }

    function watchFrame(name, onFrame, onError, options) {
        if (!allowedFrames.has(name)) {
            throw new Error('This dataframe is unavailable.')
        }
        let revision = 0
        let reading = false
        const updateLoading = () => options?.onLoadingChange?.(reading || pending.has(name))
        const unwatchLoading = subscribe(loadingListeners, name, updateLoading)
        function refresh() {
            reading = true
            updateLoading()
            const requested = ++revision
            readFrame(name, options, () => requested === revision)
                .then(
                    (frame) => requested === revision && onFrame(frame),
                    (error) => requested === revision && onError?.(error)
                )
                .finally(() => {
                    if (requested === revision) {
                        reading = false
                        updateLoading()
                    }
                })
        }
        const unsubscribe = subscribe(frameListeners, name, refresh)
        port.postMessage({ channel: 'posthog-canvas', type: 'notebook-watch', name })
        refresh()
        return () => {
            ++revision
            unsubscribe()
            unwatchLoading()
            wakeFrameReads()
        }
    }
    port.addEventListener('message', ({ data }) => {
        if (data?.channel !== 'posthog-canvas' || data.type !== 'notebook-update') {
            return
        }
        if (data.inputs) {
            const next = new Map(data.inputs.map((input) => [input.name, input]))
            for (const name of new Set([...inputs.keys(), ...next.keys()])) {
                const input = next.get(name)
                if (JSON.stringify(inputs.get(name)) === JSON.stringify(input)) {
                    continue
                }
                if (input) {
                    inputs.set(name, input)
                } else {
                    inputs.delete(name)
                    pendingInputs.delete(name)
                }
                if (!pendingInputs.has(name)) {
                    notifyInput(name)
                }
            }
        }
        const previous = pending
        if (data.pending) {
            pending = new Set(data.pending)
        }
        if (data.available) {
            available = new Set(data.available)
        }
        initialized = true
        for (const name of new Set([...previous, ...pending])) {
            if (previous.has(name) !== pending.has(name)) {
                loadingListeners.get(name)?.forEach((fn) => fn())
            }
        }
        const ready = [...previous].filter((name) => !pending.has(name))
        for (const name of new Set([...(data.frames ?? []), ...ready])) {
            frameListeners.get(name)?.forEach((fn) => fn())
        }
        wakeFrameReads()
    })
    Object.defineProperties(ph, {
        readFrame: { value: (name, options = {}) => readFrame(name, options, () => true) },
        setInput: { value: setInput },
        watchInput: { value: watchInput },
        watchFrame: { value: watchFrame },
    })
}

const notebookRuntime = (allowedFrameNames) =>
    `(()=>{const channel="posthog-canvas",bridge=new MessageChannel,allowedFrames=new Set(${JSON.stringify(allowedFrameNames)}),stateGet=ph.state.get,stateSet=ph.state.set;delete ph.state;dispatchEvent(new MessageEvent("message",{data:{channel,type:"connect"},source:parent,ports:[bridge.port1]}));parent.postMessage({channel,type:"notebook-connect",notebookApp:1,notebookRefresh:1},"*",[bridge.port2]);const preventDefault=Event.prototype.preventDefault;const blockNavigation=event=>preventDefault.call(event);globalThis.navigation?.addEventListener("navigate",blockNavigation);globalThis.addEventListener("click",event=>{if(event.target instanceof Element&&event.target.closest("a"))blockNavigation(event)},true);globalThis.addEventListener("submit",blockNavigation,true);Object.defineProperty(globalThis,"open",{value:()=>null,writable:false,configurable:false});const loadFrame=(name,options={})=>{if(typeof name!=="string"||!allowedFrames.has(name))throw new Error("Notebook dataframe is not available");return stateGet(${JSON.stringify(notebookFrameKeyPrefix)}+encodeURIComponent(name)+":"+(options.offset??0)+":"+(options.limit??100),{scope:"user"})};(${installNotebookAppRuntime.toString()})(bridge.port1,allowedFrames,stateSet,loadFrame);(${installNotebookRefresh.toString()})(bridge.port1,stateSet);})();`
// A published canvas runs the runtime baked into its artifact by this builder,
// while an unpublished one runs the desktop's sandbox document — two copies of
// the same selection behavior. The pair below is ported from the desktop's
// selectionCommentAction.ts (commentActionAnchorRect, installSelectionSettleGate)
// because this builder ships inside its own build image and cannot import that
// workspace. Change one, change the other: test_cloud_builder.py drives this
// copy through a simulated drag with the desktop suite's expectations.

// Which box the comment action anchors to. A Range spanning block elements also
// reports the wrapper boxes (paragraph, blockquote, list), so neither the
// bounding box nor the last entry marks where the user stopped selecting.
// Check boxes from visually last to first and take the first leaf box, which
// avoids scanning every pair for normal selections.
function commentActionAnchorRect(rects, fallback) {
    const boxes = []
    for (let index = 0; index < rects.length; index++) {
        const rect = rects[index]
        if (rect.width > 0 || rect.height > 0) {
            boxes.push(rect)
        }
    }
    if (boxes.length === 0) {
        return fallback
    }
    const EPSILON = 0.5
    const area = (box) => box.width * box.height
    const encloses = (outer, inner) =>
        area(outer) > area(inner) + 1 &&
        outer.left <= inner.left + EPSILON &&
        outer.right >= inner.right - EPSILON &&
        outer.top <= inner.top + EPSILON &&
        outer.bottom >= inner.bottom - EPSILON
    const candidates = boxes.slice().sort((left, right) => {
        const verticalDistance = right.bottom - left.bottom
        return Math.abs(verticalDistance) > EPSILON ? verticalDistance : right.right - left.right
    })
    for (const box of candidates) {
        if (!boxes.some((other) => other !== box && encloses(box, other))) {
            return box
        }
    }
    return candidates[0]
}

// While the user selects, the range keeps moving, so an action anchored to the
// live selection chases the cursor. The gate reports only settled selections:
//
//   selectstart / pointerdown / selection keydown -> hide
//   selectionchange                               -> ignore while gesturing
//   pointerup / selection keyup                   -> report, two frames later
//   pointercancel / blur                          -> cancel
//
// The two frames matter: the browser commits the selection AFTER the pointerup
// handler runs, so reading it synchronously returns the mid-gesture range.
function installSelectionSettleGate(doc, callbacks) {
    const view = doc.defaultView
    let selecting = false
    let keyGesture = false
    let frame = 0

    // Keys that move or extend a selection. "a" only counts with a modifier, so
    // typing the letter doesn't read as select-all.
    const isSelectionKey = (event) => {
        if (event.key === 'a' || event.key === 'A') {
            return event.metaKey || event.ctrlKey
        }
        return (
            event.key === 'Shift' ||
            event.key === 'Home' ||
            event.key === 'End' ||
            event.key === 'PageUp' ||
            event.key === 'PageDown' ||
            event.key.startsWith('Arrow')
        )
    }

    const cancelFrame = () => {
        if (frame && view?.cancelAnimationFrame) {
            view.cancelAnimationFrame(frame)
        }
        frame = 0
    }
    const settle = () => {
        cancelFrame()
        const request = view?.requestAnimationFrame
        if (!request) {
            callbacks.onSelectionSettled?.()
            return
        }
        frame = request.call(view, () => {
            frame = request.call(view, () => {
                frame = 0
                callbacks.onSelectionSettled?.()
            })
        })
    }
    const inActionUi = (target) => target instanceof Element && !!target.closest('[data-selection-comment-overlay]')
    const startGesture = () => {
        if (selecting) {
            return
        }
        selecting = true
        cancelFrame()
        callbacks.onGestureStart?.()
    }
    const cancelGesture = () => {
        if (!selecting) {
            return
        }
        selecting = false
        keyGesture = false
        cancelFrame()
        callbacks.onGestureCancel?.()
    }

    const onPointerDown = (event) => {
        // Secondary buttons open menus; they don't select.
        if (event instanceof MouseEvent && event.button > 0) {
            return
        }
        if (inActionUi(event.target)) {
            return
        }
        startGesture()
    }
    // Catches drags whose pointerdown we never saw, and keyboard selections.
    const onSelectStart = (event) => {
        if (inActionUi(event.target)) {
            return
        }
        startGesture()
    }
    const onPointerUp = (event) => {
        if (event instanceof MouseEvent && event.button > 0) {
            return
        }
        if (!selecting) {
            return
        }
        selecting = false
        keyGesture = false
        settle()
    }
    const onKeyDown = (event) => {
        if (!isSelectionKey(event)) {
            return
        }
        keyGesture = true
        startGesture()
    }
    const onKeyUp = () => {
        if (!selecting || !keyGesture) {
            return
        }
        selecting = false
        keyGesture = false
        settle()
    }
    const onSelectionChange = () => {
        if (selecting) {
            return
        }
        callbacks.onIdleSelectionChange?.()
    }

    doc.addEventListener('pointerdown', onPointerDown, true)
    doc.addEventListener('selectstart', onSelectStart, true)
    doc.addEventListener('pointerup', onPointerUp, true)
    doc.addEventListener('pointercancel', cancelGesture, true)
    doc.addEventListener('keydown', onKeyDown, true)
    doc.addEventListener('keyup', onKeyUp, true)
    doc.addEventListener('selectionchange', onSelectionChange)
    view?.addEventListener('blur', cancelGesture)
    return () => {
        cancelFrame()
        doc.removeEventListener('pointerdown', onPointerDown, true)
        doc.removeEventListener('selectstart', onSelectStart, true)
        doc.removeEventListener('pointerup', onPointerUp, true)
        doc.removeEventListener('pointercancel', cancelGesture, true)
        doc.removeEventListener('keydown', onKeyDown, true)
        doc.removeEventListener('keyup', onKeyUp, true)
        doc.removeEventListener('selectionchange', onSelectionChange)
        view?.removeEventListener('blur', cancelGesture)
    }
}

const selectionRuntime = `(()=>{const channel="posthog-canvas";let port,timer=0,published=false;const anchorRect=${commentActionAnchorRect.toString()};const settleGate=${installSelectionSettleGate.toString()};const post=message=>port?.postMessage({channel,...message}),clear=()=>{if(!published)return;published=false;post({type:"text-selection-cleared"})},clearNative=()=>{getSelection()?.removeAllRanges();clear()},report=()=>{clearTimeout(timer);timer=setTimeout(()=>{const selection=getSelection();if(!selection||selection.isCollapsed||selection.rangeCount===0){clear();return}const range=selection.getRangeAt(0);if(!document.body.contains(range.startContainer)||!document.body.contains(range.endContainer)){clear();return}const before=document.createRange();before.selectNodeContents(document.body);before.setEnd(range.startContainer,range.startOffset);const through=document.createRange();through.selectNodeContents(document.body);through.setEnd(range.endContainer,range.endOffset);const whole=document.createRange();whole.selectNodeContents(document.body);const text=whole.toString(),start=before.toString().length,end=through.toString().length,quote=text.slice(start,end);if(!quote.trim()||quote.length>10000){clear();return}const rect=anchorRect(range.getClientRects?range.getClientRects():[],range.getBoundingClientRect());published=true;post({type:"text-selection",selection:{quote,prefix:text.slice(Math.max(0,start-32),start),suffix:text.slice(end,end+32),start,end,rect:{top:rect.top,right:rect.right,bottom:rect.bottom,left:rect.left}}})},80)};addEventListener("message",event=>{if(port||event.source!==parent||event.data?.channel!==channel||event.data?.type!=="connect"||!event.ports[0])return;port=event.ports[0];port.addEventListener("message",event=>{if(event.data?.channel===channel&&event.data?.type==="clear-text-selection")clearNative()});port.start()});const abort=()=>{clearTimeout(timer);clear()};settleGate(document,{onGestureStart:abort,onSelectionSettled:report,onIdleSelectionChange:report,onGestureCancel:abort});document.addEventListener("scroll",abort,true)})();`
const highlightRuntime = `(()=>{const channel="posthog-canvas",style=document.createElement("style");style.textContent="::highlight(posthog-canvas-comment){background:rgba(250,204,21,.32);color:inherit}::highlight(posthog-canvas-comment-active){background:rgba(250,204,21,.48);color:inherit}";document.head.appendChild(style);let items=[],ranges=[],port,timer=0;const indexText=()=>{const walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT),entries=[];let text="";for(let node=walker.nextNode();node;node=walker.nextNode()){const start=text.length;text+=node.data;entries.push({node,start,end:text.length})}return{text,entries}},rangeAt=(index,start,end)=>{const find=offset=>{let low=0,high=index.entries.length-1,match=null;while(low<=high){const middle=low+high>>1,entry=index.entries[middle];if(offset<entry.start)high=middle-1;else if(offset>entry.end)low=middle+1;else{match=entry;high=middle-1}}return match},startEntry=find(start),endEntry=find(end);if(!startEntry||!endEntry)return null;const range=document.createRange();range.setStart(startEntry.node,start-startEntry.start);range.setEnd(endEntry.node,end-endEntry.start);return range},resolve=(text,anchor)=>{if(text.slice(anchor.start,anchor.end)===anchor.quote)return{start:anchor.start,end:anchor.end};const matches=[];for(let start=text.indexOf(anchor.quote);start>=0;start=text.indexOf(anchor.quote,start+Math.max(anchor.quote.length,1))){const end=start+anchor.quote.length,prefix=text.slice(Math.max(0,start-anchor.prefix.length),start),suffix=text.slice(end,end+anchor.suffix.length);matches.push({start,end,score:(anchor.prefix&&prefix===anchor.prefix?2:0)+(anchor.suffix&&suffix===anchor.suffix?2:0)})}if(matches.length===1)return matches[0];matches.sort((a,b)=>b.score-a.score);return matches[0]?.score&&matches[0].score!==matches[1]?.score?matches[0]:null},render=next=>{items=next||[];ranges=[];if(!window.Highlight||!window.CSS||!CSS.highlights)return;const normal=new Highlight,active=new Highlight,index=indexText();for(const item of items){const hit=resolve(index.text,item.anchor),range=hit&&rangeAt(index,hit.start,hit.end);if(range){ranges.push({id:item.id,range});(item.active?active:normal).add(range)}}CSS.highlights.set("posthog-canvas-comment",normal);CSS.highlights.set("posthog-canvas-comment-active",active)};addEventListener("message",event=>{if(port||event.source!==parent||event.data?.channel!==channel||event.data?.type!=="connect"||!event.ports[0])return;port=event.ports[0];port.addEventListener("message",event=>{if(event.data?.channel===channel&&event.data?.type==="set-comment-highlights")render(event.data.highlights)});port.start()});document.addEventListener("click",event=>{const selection=getSelection();if(selection&&!selection.isCollapsed)return;for(const item of ranges)for(const rect of item.range.getClientRects())if(event.clientX>=rect.left&&event.clientX<=rect.right&&event.clientY>=rect.top&&event.clientY<=rect.bottom){event.preventDefault();event.stopPropagation();port?.postMessage({channel,type:"comment-activate",id:item.id,rect:{top:rect.top,right:rect.right,bottom:rect.bottom,left:rect.left}});return}},true);const observeBody=()=>new MutationObserver(()=>{if(!items.length||timer)return;timer=setTimeout(()=>{timer=0;render(items)},500)}).observe(document.body,{childList:true,characterData:true,subtree:true});document.body?observeBody():addEventListener("DOMContentLoaded",observeBody)})();`
const keyboardRuntime = `(()=>{const channel="posthog-canvas";let port;addEventListener("message",event=>{if(port||event.source!==parent||event.data?.channel!==channel||event.data?.type!=="connect"||!event.ports[0])return;port=event.ports[0];port.start()});addEventListener("keydown",event=>{if(!port||!event.isTrusted||!event.metaKey&&!event.ctrlKey)return;port.postMessage({channel,type:"keydown",key:event.key,code:event.code,metaKey:event.metaKey,ctrlKey:event.ctrlKey,shiftKey:event.shiftKey,altKey:event.altKey})})})();`
// Selection and highlight runtimes extend the shared canvas bridge.
const platformStylesheet = `
@import "tailwindcss";
@import "@posthog/quill/tokens.css";
@import "@posthog/quill/color-system.css";
@import "@posthog/quill/base.css";
@import "@posthog/quill/primitives.css";
@import "@posthog/quill/tailwind.css";
@custom-variant dark (&:where(.dark, .dark *));

/* Recharts hardcodes a white outline on every pie sector. It disappears into a light card and
   draws a white ring around every slice on a dark one. Canvas pie charts want no slice outline. */
.recharts-pie .recharts-sector {
  stroke: none;
}

/* Stacked bar segments are separate rectangles that share an edge. Each one antialiases against
   the page behind it rather than against its neighbour, so about a quarter of the background
   stays visible in the shared pixel column and reads as a dark hairline between segments.
   Snapping the edges to whole pixels removes the partial coverage that causes it. */
.recharts-bar-rectangle path {
  shape-rendering: crispEdges;
}

/* Recharts colors each tooltip row with that row's series color over an inline white panel, so
   the text fails contrast on any theme and is unreadable on a dark one. Inverting the panel
   against the page is the highest contrast pair the theme defines, whatever the series colors
   are, and it needs !important to beat the inline background. Each row keeps its inline series
   color so the dot can read it through currentColor, while the text spans take the inverted
   color. Everything else about the panel stays at the recharts default. */
.recharts-default-tooltip {
  background-color: var(--foreground) !important;
}
.recharts-tooltip-label,
.recharts-tooltip-item > span {
  color: var(--background);
}
.recharts-tooltip-item::before {
  content: "";
  display: inline-block;
  width: 0.5rem;
  height: 0.5rem;
  margin-right: 0.375rem;
  border-radius: 9999px;
  background: currentColor;
}
`

// Entry references (module scripts, stylesheets) parsed attribute-order-
// insensitively: `<script src=... type="module">` is as valid as the reverse,
// so tags are matched first and their attributes read individually.
function entryReferences(html) {
    const references = []
    for (const tag of html.matchAll(htmlTag)) {
        const attributes = {}
        for (const attribute of tag[0].matchAll(htmlAttribute)) {
            const quote = attribute[2] !== undefined ? '"' : "'"
            attributes[attribute[1].toLowerCase()] = {
                value: attribute[2] ?? attribute[3] ?? '',
                valueStart: tag.index + attribute.index + attribute[0].indexOf(quote) + 1,
            }
        }
        let entry
        let kind
        if (tag[1].toLowerCase() === 'script' && attributes.type?.value === 'module' && attributes.src?.value) {
            entry = attributes.src
            kind = 'js'
        } else if (
            tag[1].toLowerCase() === 'link' &&
            attributes.rel?.value === 'stylesheet' &&
            attributes.href?.value &&
            !/^https:\/\//i.test(attributes.href.value)
        ) {
            // A remote HTTPS stylesheet is not a local build entry, so it stays
            // in the emitted HTML and loads at runtime under the declared-origin
            // style-src CSP. Only local stylesheets are bundled here.
            entry = attributes.href
            kind = 'css'
        } else {
            continue
        }
        references.push({ reference: entry.value, kind, valueStart: entry.valueStart })
    }
    return references
}

function rewriteEntryReferences(html, reference, replacement, kind) {
    for (const entry of entryReferences(html).reverse()) {
        if (entry.reference === reference && entry.kind === kind) {
            html = html.slice(0, entry.valueStart) + replacement + html.slice(entry.valueStart + reference.length)
        }
    }
    return html
}

function diagnostic(code, message, file, line) {
    return {
        severity: 'error',
        code,
        message: String(message).slice(0, 10000),
        ...(file ? { path: file } : {}),
        ...(line ? { line } : {}),
    }
}

function sha256(content) {
    return createHash('sha256').update(content, 'utf8').digest('hex')
}

function normalize(value) {
    return value.replace(/^\.?\//, '')
}

function packageName(specifier) {
    return specifier.startsWith('@') ? specifier.split('/').slice(0, 2).join('/') : specifier.split('/')[0]
}

function resolveFile(files, importer, specifier) {
    const base = path.posix.normalize(path.posix.join(path.posix.dirname(importer), specifier))
    if (base.startsWith('..')) {
        return null
    }
    return extensions.map((extension) => base + extension).find((candidate) => candidate in files) ?? null
}

function loader(file) {
    const extension = path.posix.extname(file)
    return (
        {
            '.ts': 'ts',
            '.tsx': 'tsx',
            '.jsx': 'jsx',
            '.css': 'css',
            '.json': 'json',
            '.svg': 'dataurl',
            '.txt': 'text',
        }[extension] ?? 'js'
    )
}

function assetLoader(contentType) {
    return contentType === 'application/wasm' || contentType === 'application/octet-stream' ? 'binary' : 'dataurl'
}

function resolveStylesheet(id, base) {
    const resolved = id.startsWith('.')
        ? path.resolve(base, id)
        : builderRequire.resolve(id === 'tailwindcss' ? 'tailwindcss/index.css' : id)
    return {
        path: resolved,
        base: path.dirname(resolved),
        content: readFileSync(resolved, 'utf8'),
    }
}

async function buildPlatformStyles(project) {
    const compiler = await compile(platformStylesheet, {
        base: builderDirectory,
        loadStylesheet: resolveStylesheet,
    })
    const scanner = new Scanner({ sources: compiler.sources })
    const candidates = new Set(scanner.scan())
    const sourceFiles = Object.entries(project.files)
        .filter(([, content]) => typeof content === 'string')
        .map(([filename, content]) => ({
            content,
            extension: path.posix.extname(filename).slice(1) || 'html',
        }))
    for (const candidate of scanner.scanFiles(sourceFiles)) {
        candidates.add(candidate)
    }
    return compiler.build([...candidates])
}

function validate(project) {
    const diagnostics = []
    // Sources persist the SDK version they were authored against, so every
    // version ever scaffolded must keep building, so the list only grows.
    if (!contract.supportedSdkVersions.includes(project.canvasSdkVersion)) {
        diagnostics.push(diagnostic('unsupported_sdk', 'Canvas SDK version is unavailable'))
    }
    for (const [name, version] of Object.entries(project.dependencies ?? {})) {
        if (!admitted[name]) {
            diagnostics.push(diagnostic('dependency_not_admitted', `dependency "${name}" is not platform-supported`))
        } else if (admitted[name][0] !== version) {
            diagnostics.push(
                diagnostic('dependency_version_mismatch', `dependency "${name}" must use ${admitted[name][0]}`)
            )
        }
    }
    const html = project.files?.[project.entryHtml]
    if (typeof html !== 'string') {
        diagnostics.push(diagnostic('entry_not_found', 'Canvas entry HTML does not exist', project.entryHtml))
    } else if (forbiddenHtml.test(html)) {
        diagnostics.push(
            diagnostic('forbidden_url_scheme', 'Canvas HTML contains a forbidden URL scheme', project.entryHtml)
        )
    }
    return diagnostics
}

async function bundleEntry(project, entry) {
    const files = project.files
    const plugin = {
        name: 'canvas-virtual-fs',
        setup(pluginBuild) {
            pluginBuild.onResolve({ filter: /.*/ }, async (args) => {
                if (args.pluginData?.platformDependency) {
                    return undefined
                }
                if (args.kind === 'entry-point') {
                    return { path: normalize(args.path), namespace: 'canvas' }
                }
                if (!['canvas', 'canvas-worker'].includes(args.namespace)) {
                    return undefined
                }
                if (args.path === canvasSdkSpecifier) {
                    return { path: canvasSdkSpecifier, namespace: 'canvas-sdk' }
                }
                if (args.path.startsWith('.') || args.path.startsWith('/')) {
                    const workerImport = args.path.endsWith('?worker')
                    const requestedPath = workerImport ? args.path.slice(0, -7) : args.path
                    const specifier = requestedPath.startsWith('/') ? `./${normalize(requestedPath)}` : requestedPath
                    const resolved = resolveFile(files, args.importer, specifier)
                    if (resolved) {
                        return { path: resolved, namespace: workerImport ? 'canvas-worker' : 'canvas' }
                    }
                    const asset = resolveFile(project.assets ?? {}, args.importer, specifier)
                    return asset
                        ? { path: asset, namespace: 'canvas-asset' }
                        : { errors: [{ text: `cannot resolve "${args.path}"` }] }
                }
                const name = packageName(args.path)
                if (!Object.hasOwn(project.dependencies, name) || !Object.hasOwn(admitted, name)) {
                    return { errors: [{ text: `import_not_declared: "${args.path}"` }] }
                }
                if (args.path !== name && !Object.hasOwn(runtimeImports, args.path)) {
                    return { errors: [{ text: `import_not_declared: "${args.path}"` }] }
                }
                return pluginBuild.resolve(args.path, {
                    kind: args.kind,
                    resolveDir: builderDirectory,
                    pluginData: { platformDependency: true },
                })
            })
            pluginBuild.onLoad({ filter: /.*/, namespace: 'canvas-sdk' }, () => ({
                contents: canvasSdkModule,
                loader: 'js',
            }))
            pluginBuild.onLoad({ filter: /.*/, namespace: 'canvas' }, (args) => ({
                contents: files[args.path],
                loader: loader(args.path),
                resolveDir: '/',
            }))
            pluginBuild.onLoad({ filter: /.*/, namespace: 'canvas-asset' }, (args) => {
                const asset = project.assets?.[args.path]
                return asset
                    ? {
                          contents: Uint8Array.from(Buffer.from(asset.content, 'base64')),
                          loader: assetLoader(asset.contentType),
                      }
                    : null
            })
            pluginBuild.onLoad({ filter: /.*/, namespace: 'canvas-worker' }, async (args) => {
                const source = files[args.path]
                if (source === undefined) {
                    return null
                }
                const compiled = await bundleEntry(project, args.path)
                const code = (compiled.outputFiles ?? [])
                    .filter((output) => output.path.endsWith('.js'))
                    .map((output) => output.text)
                    .join('\n')
                return {
                    contents: `export default URL.createObjectURL(new Blob([${JSON.stringify(code)}],{type:"text/javascript"}));`,
                    loader: 'js',
                }
            })
        },
    }
    return build({
        entryPoints: [entry],
        bundle: true,
        write: false,
        format: 'esm',
        platform: 'browser',
        target: 'es2022',
        jsx: 'automatic',
        tsconfigRaw: {},
        minify: true,
        sourcemap: false,
        logLevel: 'silent',
        outdir: 'out',
        plugins: [plugin],
    })
}

function artifact(pathname, content) {
    return { path: pathname, content, contentHash: sha256(content), sizeBytes: Buffer.byteLength(content, 'utf8') }
}

async function buildCanvas(project, imageSources = []) {
    const diagnostics = validate(project)
    if (diagnostics.length) {
        return { contractVersion: 1, status: 'failed', diagnostics }
    }
    project = { ...project, files: { ...project.files }, dependencies: { ...project.dependencies } }
    let html = project.files[project.entryHtml]
    let legacy = null
    if (
        project.files['src/canvas.tsx'] &&
        entryReferences(html).some(({ reference, kind }) => reference === '/src/canvas.tsx' && kind === 'js')
    ) {
        legacy = { legacyComponentPath: 'src/canvas.tsx', legacyCode: project.files['src/canvas.tsx'] }
        project.files['src/canvas-entry.tsx'] =
            'import React from "react"; import { createRoot } from "react-dom/client"; import Canvas from "./canvas"; const root = document.getElementById("root"); if (root) createRoot(root).render(React.createElement(Canvas));'
        html = rewriteEntryReferences(html, '/src/canvas.tsx', '/src/canvas-entry.tsx', 'js')
        project.files[project.entryHtml] = html
        // The injected mount is platform code, not the author's — admit the react/
        // react-dom it needs even when the source only declared react.
        for (const runtime of ['react', 'react-dom']) {
            project.dependencies[runtime] ??= admitted[runtime][0]
        }
    }
    const refs = entryReferences(html)
    if (!refs.length) {
        return {
            contractVersion: 1,
            status: 'failed',
            diagnostics: [
                diagnostic(
                    'no_entry_module',
                    'Canvas HTML references no module scripts or stylesheets',
                    project.entryHtml
                ),
            ],
        }
    }
    const files = []
    let platformCss = ''
    try {
        for (const { reference, kind } of refs) {
            const entry = normalize(reference)
            if (!(entry in project.files)) {
                return {
                    contractVersion: 1,
                    status: 'failed',
                    diagnostics: [
                        diagnostic('entry_not_found', `Canvas entry ${entry} does not exist`, project.entryHtml),
                    ],
                }
            }
            const result = await bundleEntry(project, entry)
            let javascript = ''
            let css = ''
            for (const output of result.outputFiles ?? []) {
                output.path.endsWith('.css') ? (css = output.text) : (javascript = output.text)
            }
            const content = kind === 'css' ? css : javascript
            const emitted = `assets/${path.posix.basename(entry).replace(/\.[^.]+$/, '')}-${sha256(content).slice(0, 10)}.${kind}`
            files.push(artifact(emitted, content))
            html = rewriteEntryReferences(html, reference, `./${emitted}`, kind)
            if (kind === 'js' && css) {
                const cssPath = `assets/${path.posix.basename(entry).replace(/\.[^.]+$/, '')}-${sha256(css).slice(0, 10)}.css`
                files.push(artifact(cssPath, css))
                const stylesheet = `<link rel="stylesheet" href="./${cssPath}" />`
                html = html.includes('</head>')
                    ? html.replace('</head>', `${stylesheet}</head>`)
                    : `${stylesheet}${html}`
            }
        }
        platformCss = await buildPlatformStyles(project)
    } catch (error) {
        const errors = error?.errors ?? []
        return {
            contractVersion: 1,
            status: 'failed',
            diagnostics: errors.length
                ? errors
                      .slice(0, 500)
                      .map((entry) =>
                          diagnostic(
                              entry.text.startsWith('import_not_declared:') ? 'import_not_declared' : 'bundle_error',
                              entry.text,
                              entry.location?.file?.replace(/^canvas:/, ''),
                              entry.location?.line
                          )
                      )
                : [diagnostic('bundle_error', error instanceof Error ? error.message : String(error))],
        }
    }
    const cssPath = `assets/canvas-platform-${sha256(platformCss).slice(0, 10)}.css`
    files.push(artifact(cssPath, platformCss))
    const allowedNotebookFrames = project.capabilities?.posthog?.notebookFrames
    const notebookBridge = Array.isArray(allowedNotebookFrames) ? `\n${notebookRuntime(allowedNotebookFrames)}` : ''
    files.push(
        artifact(
            runtimePath,
            `${runtime(Array.isArray(allowedNotebookFrames))}${notebookBridge}\n${selectionRuntime}\n${highlightRuntime}\n${keyboardRuntime}`
        )
    )
    // The meta policy intersects with the response header, so it lists the same image sources.
    const projectCsp = imageSources.length
        ? csp.replace("img-src 'self' data: blob:", `img-src 'self' data: blob: ${imageSources.join(' ')}`)
        : csp
    // `sandbox` is ignored in a <meta> policy and logs a console warning on every
    // artifact load; the artifact origin delivers it via the response header.
    const metaCsp = projectCsp.replace(/^sandbox[^;]*;\s*/, '')
    const head = `<meta http-equiv="Content-Security-Policy" content="${metaCsp}" /><link rel="stylesheet" href="./${cssPath}" /><script src="./${runtimePath}"></script>`
    html = html.includes('<head>') ? html.replace('<head>', `<head>${head}`) : `${head}${html}`
    files.unshift(artifact(project.entryHtml, html))
    const manifest = {
        entryHtml: project.entryHtml,
        assets: files.map(({ path, contentHash, sizeBytes }) => ({ path, contentHash, sizeBytes })),
        dependencies: project.dependencies,
        canvasSdkVersion: project.canvasSdkVersion,
        capabilities: project.capabilities ?? {
            posthog: { insights: [], inlineQueries: false, captureEvents: [] },
            network: { origins: [] },
        },
        // Component-kind canvases freeze their placement contract (size,
        // config schema) into the artifact, like capabilities: the grid host
        // holds a placed widget to the contract its build shipped with.
        ...(project.component ? { component: project.component } : {}),
        ...legacy,
    }
    return { contractVersion: 1, status: 'ready', diagnostics: [], manifest, files }
}

let input = ''
for await (const chunk of process.stdin) {
    input += chunk
}
try {
    const request = JSON.parse(input)
    process.stdout.write(JSON.stringify(await buildCanvas(request.project, request.imageSources)))
} catch (error) {
    process.stdout.write(
        JSON.stringify({
            contractVersion: 1,
            status: 'failed',
            diagnostics: [diagnostic('invalid_build_request', error instanceof Error ? error.message : String(error))],
        })
    )
}
