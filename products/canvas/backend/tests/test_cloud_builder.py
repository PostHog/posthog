import os
import re
import json
import hashlib
import tempfile
import subprocess
from pathlib import Path
from typing import Any

from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from products.canvas.backend.build_service import node_executable, run_cloud_builder, validate_builder_output
from products.canvas.backend.contract import (
    allowed_import_specifiers,
    canvas_sdk_version,
    platform_dependencies,
    uploaded_media_source,
)
from products.canvas.backend.presentation.serializers import CanvasSourceProjectSerializer
from products.canvas.backend.source import _PLATFORM_ELEMENT_TOKENS, synthetic_source_project, validate_source_project


class TestCanvasCloudBuilder(SimpleTestCase):
    @parameterized.expand(
        [
            ("double_quotes", 'src="/src/canvas.tsx"'),
            ("single_quotes", "src='/src/canvas.tsx'"),
            ("attribute_whitespace", "src = '/src/canvas.tsx'"),
            ("data_src_before_src", 'data-src="/src/canvas.tsx" src="/src/canvas.tsx"'),
            ("quoted_src_before_src", 'data-config="mode src=\'/src/canvas.tsx\'" src="/src/canvas.tsx"'),
            ("quoted_generated_entry", 'data-config="mode src=\'/src/canvas-entry.tsx\'" src="/src/canvas.tsx"'),
            ("quoted_greater_than", 'data-config="> src=\'/src/canvas.tsx\'" src="/src/canvas.tsx"'),
        ]
    )
    def test_legacy_canvas_build_mounts_react_and_injects_the_runtime_bridge(
        self, _name: str, source_attribute: str
    ) -> None:
        payload = synthetic_source_project(
            'import React from "react"; export default function Canvas() { return <div>Hello</div> }'
        )
        payload["files"]["index.html"] = payload["files"]["index.html"].replace(
            'src="/src/canvas.tsx"', source_attribute
        )

        result = run_cloud_builder(payload)

        self.assertEqual(result["status"], "ready", result["diagnostics"])
        validate_builder_output(result)
        javascript = "\n".join(file["content"] for file in result["files"] if file["path"].endswith(".js"))
        html = next(file["content"] for file in result["files"] if file["path"] == "index.html")
        self.assertIn("createRoot", javascript)
        self.assertIn("canvas-runtime", html)
        if config_attribute := re.search(r'data-config="[^"]*"', source_attribute):
            self.assertIn(config_attribute.group(0), html)
        meta_csp = html.split('content="', 1)[1].split('"', 1)[0]
        self.assertNotIn("sandbox", meta_csp.split(";")[0])
        self.assertIn("default-src 'none'", meta_csp)

    def test_legacy_canvas_build_compiles_tailwind_and_quill_styles(self) -> None:
        payload = synthetic_source_project(
            'import { Button } from "@posthog/quill"; '
            'export default function Canvas() { return <div className="grid gap-4 p-6 md:grid-cols-2">'
            "<Button>Save</Button></div> }"
        )

        result = run_cloud_builder(payload)

        self.assertEqual(result["status"], "ready", result["diagnostics"])
        validate_builder_output(result)
        html = next(file["content"] for file in result["files"] if file["path"] == "index.html")
        stylesheet = next(
            file
            for file in result["files"]
            if file["path"].startswith("assets/canvas-platform-") and file["path"].endswith(".css")
        )
        self.assertIn(f"./{stylesheet['path']}", html)
        self.assertIn(".grid", stylesheet["content"])
        self.assertIn(".p-6", stylesheet["content"])
        self.assertIn(".md\\:grid-cols-2", stylesheet["content"])
        self.assertIn(".quill-button", stylesheet["content"])
        self.assertIn("--background", stylesheet["content"])
        # Source validation rejects author declarations of the tokens Quill sets
        # on every element; that list must follow the pinned Quill version.
        universal_rule = re.search(r"^\* \{\n(.*?)^\}", stylesheet["content"], re.MULTILINE | re.DOTALL)
        assert universal_rule is not None
        self.assertEqual(
            set(re.findall(r"^\s*--([\w-]+):", universal_rule.group(1), re.MULTILINE)), _PLATFORM_ELEMENT_TOKENS
        )

    def test_publication_validation_allows_relative_worker_and_asset_imports(self) -> None:
        payload = synthetic_source_project(
            'import workerUrl from "./sum.worker.ts?worker"; import image from "../assets/pixel.png"; void workerUrl; void image'
        )
        payload["files"]["src/sum.worker.ts"] = 'self.postMessage("ready")'
        payload["assets"] = {
            "assets/pixel.png": {"encoding": "base64", "contentType": "image/png", "content": "iVBORw0KGgo="}
        }

        diagnostics = validate_source_project(payload)

        self.assertNotIn("import_not_allowed", [item["code"] for item in diagnostics])

    def _project(self, source: str) -> dict[str, Any]:
        return {
            "schemaVersion": 1,
            "files": {
                "index.html": '<div id="root"></div><script type="module" src="/src/main.ts"></script>',
                "src/main.ts": source,
            },
            "entryHtml": "index.html",
            "dependencies": {},
            "canvasSdkVersion": canvas_sdk_version(),
        }

    def _notebook_project(self, source: str, frame_names: list[str] | None = None) -> dict[str, Any]:
        project = self._project(source)
        project["capabilities"] = {
            "posthog": {
                "insights": [],
                "inlineQueries": False,
                "captureEvents": [],
                "state": ["user"],
                "notebookFrames": frame_names or [],
            },
            "network": {"origins": []},
        }
        return project

    def test_notebook_runtime_is_isolated_from_generated_source(self) -> None:
        result = run_cloud_builder(self._notebook_project("void ph.readFrame"))

        self.assertEqual(result["status"], "ready", result["diagnostics"])
        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        generated = "\n".join(
            file["content"]
            for file in result["files"]
            if file["path"].endswith(".js") and file["path"] != "assets/canvas-runtime.js"
        )
        self.assertIn('type:"notebook-connect"', runtime)
        self.assertIn("__posthog_notebook_frame__:", runtime)
        self.assertIn("blockNavigation", runtime)
        self.assertNotIn("notebook-connect", generated)

    def test_notebook_runtime_keeps_navigation_blocked_after_source_mutates_event_prototype(self) -> None:
        result = run_cloud_builder(self._notebook_project("void ph.readFrame"))
        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        harness = "\n".join(
            [
                "const listeners = {};",
                "const timers = new Map();",
                "let timerId = 0;",
                "globalThis.window = globalThis;",
                "globalThis.parent = { postMessage: () => {} };",
                'globalThis.document = { readyState: "complete", body: {}, head: { appendChild: () => {} }, addEventListener: () => {}, createElement: () => ({}) };',
                'globalThis.location = { hash: "" };',
                "globalThis.MutationObserver = class { observe() {} };",
                "globalThis.Element = class {};",
                "globalThis.Event = class { preventDefault() { this.defaultPrevented = true; } };",
                "globalThis.MessageEvent = class { constructor(_type, init) { Object.assign(this, init); } };",
                "globalThis.navigation = { addEventListener: (type, fn) => { (listeners[type] ||= []).push(fn); } };",
                "globalThis.addEventListener = (type, fn) => { (listeners[type] ||= []).push(fn); };",
                "globalThis.dispatchEvent = () => {};",
                "globalThis.setTimeout = (fn) => { timers.set(++timerId, fn); return timerId; };",
                "globalThis.clearTimeout = (id) => { timers.delete(id); };",
                runtime,
                "Event.prototype.preventDefault = () => {};",
                "const event = new Event();",
                "for (const listener of listeners.navigate) listener(event);",
                'if (!event.defaultPrevented) { console.error("navigation was not prevented"); process.exit(1); }',
                'if (open("https://example.com") !== null) { console.error("open did not return null"); process.exit(1); }',
                "process.exit(0);",
            ]
        )

        process = subprocess.run([node_executable()], input=harness, capture_output=True, text=True, timeout=60)

        self.assertEqual(process.returncode, 0, process.stderr or process.stdout)

    def test_notebook_runtime_hides_state_and_enforces_allowed_frame_names(self) -> None:
        result = run_cloud_builder(self._notebook_project("void ph.readFrame", ["public_df"]))
        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        self._check_notebook_runtime(
            runtime,
            """
            if ("state" in ph) throw new Error("state remained public");
            require("node:assert/strict").throws(() => ph.readFrame("private_df"));
            ph.readFrame("public_" + "df");
            process.exit(0);
        """,
        )

    def test_notebook_inputs_reflect_rapid_edits_before_the_host_replies(self) -> None:
        result = run_cloud_builder(self._notebook_project("void ph.watchInput"))
        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        self._check_notebook_runtime(
            runtime,
            """
            const assert = require("node:assert/strict");
            const seen = [];
            const channel = "posthog-canvas";
            const initialized = new Promise((resolve) => ph.watchInput("weeks", value => {
                if (value !== undefined) { seen.push(value); resolve(); }
            }));
            host.on("message", message => {
                if (message.method !== "stateSet") return;
                const value = message.payload.value;
                host.postMessage({channel, type:"data-response", id:message.id,
                    ok: value <= 6, result: {value}, error: "Out of range"});
            });
            host.postMessage({channel, type:"notebook-update", frames:[],
                inputs:[{name:"weeks", type:"number", label:"Weeks", value:2}]});
            (async () => {
                await initialized;
                const beforeInput = timerId;
                const forward = ph.setInput("weeks", 3);
                assert.equal(timerId, beforeInput, "An input change must wait for the user to confirm");
                const back = ph.setInput("weeks", 2);
                assert.deepEqual(seen, [2,3,2]);
                await Promise.all([forward, back]);
                await assert.rejects(ph.setInput("weeks", 7), /Out of range/);
                assert.deepEqual(seen, [2,3,2,7,2]);
                process.exit(0);
            })().catch(error => { console.error(error); process.exit(1); });
        """,
        )

    @parameterized.expand(
        [
            (
                "cleared_date",
                {"type": "date", "kind": "auto", "value": "2026-01-01"},
                {"value": "2026-01-02"},
                "",
                None,
            ),
            (
                "boolean_dropdown",
                {"type": "boolean", "kind": "select", "options": ["true", "false"], "value": False},
                {"options": ["false", "true"], "value": True},
                "false",
                False,
            ),
            (
                "query_dropdown",
                {"type": "string", "kind": "query_select", "options": ["US", "GB"], "value": "GB"},
                {"options": ["DE", "FR"], "value": "FR"},
                "DE",
                "DE",
            ),
            (
                "empty_query_choices",
                {"type": "string", "kind": "query_select", "options": ["GB"], "value": "GB"},
                {"options": []},
                None,
                None,
            ),
            (
                "missing_list_choices",
                {"type": "list", "kind": "query_select", "options": ["GB", "FR"], "value": ["GB", "FR"]},
                {"options": ["US"]},
                None,
                [],
            ),
            (
                "list_with_commas",
                {"type": "list", "kind": "auto", "value": ["New York, NY", "London"]},
                {"value": ["New York, NY", "London"]},
                '["New York, NY", "London", "Berlin"]',
                ["New York, NY", "London", "Berlin"],
            ),
        ]
    )
    def test_notebook_controls_preserve_values_and_refresh_options(
        self,
        _name: str,
        initial: dict[str, Any],
        refreshed: dict[str, Any],
        edit: str | None,
        expected: Any,
    ) -> None:
        result = run_cloud_builder(self._notebook_project("void ph.watchInput"))
        self.assertEqual(result["status"], "ready", result["diagnostics"])
        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        self._check_notebook_runtime(
            runtime,
            f"const scenario = {json.dumps({'initial': initial, 'refreshed': refreshed, 'edit': edit, 'expected': expected})};"
            + """
            const assert = require("node:assert/strict");
            class ControlElement {
                constructor(tag) {
                    this.tagName = tag.toUpperCase();
                    this.children = []; this.style = {}; this.listeners = new Map();
                    this.attributes = {}; this._value = ""; this._type = "text";
                }
                get type() { return this.tagName === "SELECT" ? (this.multiple ? "select-multiple" : "select-one") : this._type; }
                set type(value) { this._type = value; }
                get options() { return this.children; }
                get selectedOptions() { return this.options.filter(option => option.selected); }
                get value() { return this.tagName === "SELECT" ? this.selectedOptions[0]?.value ?? "" : this._value; }
                set value(value) {
                    if (this.tagName === "SELECT") {
                        this.options.forEach(option => { option.selected = option.value === value; });
                    } else { this._value = value; }
                }
                append(...items) {
                    this.children.push(...items);
                    if (this.tagName === "SELECT" && !this.multiple && !this.selectedOptions.length && this.options.length) {
                        this.options[0].selected = true;
                    }
                }
                prepend(...items) { this.children.unshift(...items); }
                add(option) { this.append(option); }
                replaceChildren(...items) { this.children = []; this.append(...items); }
                setAttribute(name, value) { this.attributes[name] = value; }
                setCustomValidity(value) { this.validationMessage = value; }
                addEventListener(type, fn) { this.listeners.set(type, fn); }
                dispatchEvent(event) { this.listeners.get(event.type)?.(event); }
                remove() {}
            }
            globalThis.Option = class {
                constructor(text, value) { this.text = text; this.value = value; this.selected = false; }
            };
            document.createElement = tag => new ControlElement(tag);
            document.body = new ControlElement("body");
            const channel = "posthog-canvas";
            let checkpoint = 0;
            function update(input) {
                const next = ++checkpoint;
                return new Promise(resolve => {
                    const unsubscribe = ph.watchInput("checkpoint", value => {
                        if (value === next) { unsubscribe(); resolve(); }
                    });
                    host.postMessage({channel, type:"notebook-update", frames:[], inputs:[
                        {name:"filter", label:"Filter", ...input},
                        {name:"checkpoint", type:"number", value:next}
                    ]});
                });
            }
            function assertControl(field, input) {
                assert.equal(field.tagName, input.options ? "SELECT" : "INPUT");
                if (field.multiple) {
                    assert.deepEqual(field.selectedOptions.map(option => option.value), input.value);
                } else {
                    assert.equal(field.value, Array.isArray(input.value) ? JSON.stringify(input.value) : String(input.value));
                }
                if (input.options) {
                    const selected = Array.isArray(input.value) ? input.value : [String(input.value)];
                    const missing = selected.filter(value => !input.options.includes(value));
                    assert.deepEqual(field.options.map(option => option.value), [...input.options, ...missing]);
                    for (const option of field.options) {
                        assert.equal(option.disabled, missing.includes(option.value));
                    }
                }
            }
            (async () => {
                await update(scenario.initial);
                const field = document.body.children[0].children[0].children[0];
                assertControl(field, scenario.initial);
                const refreshed = {...scenario.initial, ...scenario.refreshed};
                await update(refreshed);
                assert.equal(document.body.children[0].children[0].children[0], field);
                assertControl(field, refreshed);
                const written = new Promise(resolve => host.on("message", message => {
                    if (message.method !== "stateSet") return;
                    host.postMessage({channel, type:"data-response", id:message.id, ok:true, result:{value:message.payload.value}});
                    resolve(message.payload.value);
                }));
                if (scenario.edit === null) {
                    const [_, status, clear] = document.body.children[0].children[0].children;
                    assert.match(status.textContent, /outside the available choices/);
                    assert.equal(clear.hidden, false);
                    clear.dispatchEvent({type:"click"});
                } else {
                    field.value = scenario.edit;
                    field.dispatchEvent({type:"change"});
                }
                assert.deepEqual(await written, scenario.expected);
                process.exit(0);
            })().catch(error => { console.error(error); process.exit(1); });
            """,
        )

    def test_notebook_subscriptions_queue_reads_within_bridge_capacity(self) -> None:
        frames = [f"frame{index}" for index in range(12)]
        result = run_cloud_builder(self._notebook_project("void ph.watchFrame", frames))
        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        self._check_notebook_runtime(
            runtime,
            f"const frames = {json.dumps(frames)};"
            + """
            const assert = require("node:assert/strict");
            let active = 0;
            host.on("message", message => {
                if (message.method !== "stateGet") return;
                if (++active > 8) { console.error("Bridge capacity exceeded"); process.exit(1); }
                require("node:timers").setTimeout(() => {
                    --active;
                    host.postMessage({channel:"posthog-canvas", type:"data-response", id:message.id,
                        ok:true, result:{name:message.payload.key.split(":")[1], rows:[[42]]}});
                }, 10);
            });
            Promise.all(frames.map(name => new Promise((resolve, reject) => {
                ph.watchFrame(name, frame => {
                    assert.equal(frame.name, name);
                    assert.deepEqual(frame.rows, [[42]]);
                    resolve();
                }, reject);
            }))).then(() => process.exit(0), error => { console.error(error); process.exit(1); });
            """,
        )

    def test_notebook_subscriptions_skip_unmounted_and_superseded_queued_reads(self) -> None:
        frames = [f"frame{index}" for index in range(6)]
        result = run_cloud_builder(self._notebook_project("void ph.watchFrame", frames))
        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        self._check_notebook_runtime(
            runtime,
            f"const frames = {json.dumps(frames)};"
            + """
            const assert = require("node:assert/strict");
            const reads = [];
            const held = [];
            const reply = message => host.postMessage({channel:"posthog-canvas", type:"data-response",
                id:message.id, ok:true, result:{name:message.payload.key.split(":")[1], rows:[[42]]}});
            host.on("message", message => {
                if (message.method !== "stateGet") return;
                reads.push(message.payload.key.split(":")[1]);
                if (reads.length <= 4) {
                    held.push(message);
                    if (held.length === 4) {
                        host.postMessage({channel:"posthog-canvas", type:"notebook-update", frames:["frame5"]});
                        host.postMessage({channel:"posthog-canvas", type:"notebook-update", frames:["frame5"]});
                        host.postMessage({channel:"posthog-canvas", type:"notebook-update",
                            inputs:[{name:"release", type:"boolean", value:true}]});
                    }
                } else reply(message);
            });
            ph.watchInput("release", value => { if (value) held.forEach(reply); });
            let completed = 0;
            const unsubscribe = frames.map(name => ph.watchFrame(name, frame => {
                assert.notEqual(name, "frame4");
                assert.equal(frame.name, name);
                if (++completed === 5) {
                    assert.deepEqual(reads.sort(), ["frame0", "frame1", "frame2", "frame3", "frame5"]);
                    process.exit(0);
                }
            }, error => { console.error(error); process.exit(1); }));
            unsubscribe[4]();
            """,
        )

    def test_notebook_ready_sources_bypass_pending_reads_and_resume_without_row_changes(self) -> None:
        frames = [f"frame{index}" for index in range(6)]
        pending = [*frames[:4], frames[5]]
        result = run_cloud_builder(self._notebook_project("void ph.watchFrame", frames))
        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        self._check_notebook_runtime(
            runtime,
            f"const frames = {json.dumps(frames)};"
            + """
            const assert = require('node:assert/strict');
            const reads = [];
            host.on('message', message => {
                if (message.method !== 'stateGet') return;
                const name = message.payload.key.split(':')[1];
                if (!reads.length) assert.equal(name, 'frame4');
                reads.push(name);
                host.postMessage({channel:'posthog-canvas', type:'data-response', id:message.id,
                    ok:true, result:{name, rows:[[42]]}});
            });
            const subscriptions = frames.slice(0, 5).map(name => new Promise((resolve, reject) => {
                ph.watchFrame(name, frame => {
                    assert.equal(frame.name, name);
                    if (name === 'frame4') {
                        assert.deepEqual(reads, ['frame4']);
                        assert.equal(timers.size, 0);
                        host.postMessage({channel:'posthog-canvas', type:'notebook-update', frames:[], pending:[]});
                    }
                    resolve();
                }, reject);
            }));
            Promise.all([...subscriptions, ph.readFrame('frame5')]).then(results => {
                assert.equal(results[5].name, 'frame5');
                assert.deepEqual(reads.sort(), frames);
                process.exit(0);
            }, error => {console.error(error);process.exit(1)});
            """,
            initial_pending=pending,
        )

    def test_notebook_reads_available_rows_while_the_source_is_pending(self) -> None:
        result = run_cloud_builder(self._notebook_project("void ph.watchFrame", ["cached"]))
        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        self._check_notebook_runtime(
            runtime,
            """
            const assert = require('node:assert/strict');
            let loading;
            host.postMessage({channel:'posthog-canvas', type:'notebook-update', frames:[],
                pending:['cached'], available:['cached']});
            host.on('message', message => {
                if (message.method !== 'stateGet') return;
                host.postMessage({channel:'posthog-canvas', type:'data-response', id:message.id,
                    ok:true, result:{name:'cached', rows:[[42]]}});
            });
            ph.watchFrame('cached', frame => {
                assert.deepEqual(frame.rows, [[42]]);
                assert.equal(loading, true);
                process.exit(0);
            }, error => {console.error(error);process.exit(1)}, {onLoadingChange: value => loading = value});
            require('node:timers').setTimeout(() => {console.error('cached rows blocked');process.exit(1)}, 1000);
            """,
            initial_pending=["cached"],
        )

    def _check_notebook_runtime(self, runtime: str, checks: str, initial_pending: list[str] | None = None) -> None:
        harness = "\n".join(
            [
                "const listeners = {};",
                "const timers = new Map();",
                "let timerId = 0;",
                "globalThis.window = globalThis;",
                "globalThis.parent = { postMessage: (_data, _target, ports) => { globalThis.host = ports[0]; } };",
                'globalThis.document = { readyState: "complete", documentElement: { classList: { toggle: () => {} }, style: {} }, body: {}, head: { appendChild: () => {} }, addEventListener: () => {}, createElement: () => ({}) };',
                'globalThis.location = { hash: "" };',
                "globalThis.MutationObserver = class { observe() {} };",
                "globalThis.Element = class {};",
                "globalThis.Event = class { preventDefault() {} };",
                "globalThis.MessageEvent = class { constructor(_type, init) { Object.assign(this, init); } };",
                "globalThis.addEventListener = (type, fn) => { (listeners[type] ||= []).push(fn); };",
                "globalThis.dispatchEvent = (event) => { for (const fn of listeners.message ?? []) fn(event); };",
                "globalThis.setTimeout = (fn) => { timers.set(++timerId, fn); return timerId; };",
                "globalThis.clearTimeout = (id) => { timers.delete(id); };",
                runtime,
                "host.postMessage({channel:'posthog-canvas', type:'notebook-update', frames:[], inputs:[], pending:"
                + json.dumps(initial_pending or [])
                + "});",
                checks,
            ]
        )

        process = subprocess.run([node_executable()], input=harness, capture_output=True, text=True, timeout=60)

        self.assertEqual(process.returncode, 0, process.stderr or process.stdout)

    def test_builds_vanilla_typescript_with_the_shared_contract(self) -> None:
        project = self._project('document.querySelector("#root")!.textContent = "Hello"')
        project["files"]["src/canvas.tsx"] = "export default function Canvas() { return null }"
        config_attribute = "data-config=\"mode src='/src/canvas.tsx'; module='/src/main.ts'\""
        project["files"]["index.html"] = project["files"]["index.html"].replace(
            "<script ", f"<script {config_attribute} "
        )
        result = run_cloud_builder(project)

        files, manifest, diagnostics = validate_builder_output(result)
        self.assertEqual(diagnostics, [])
        self.assertEqual(manifest["entryHtml"], "index.html")
        self.assertFalse(manifest["capabilities"]["posthog"]["inlineQueries"])
        self.assertTrue(any(file["path"].endswith(".js") for file in files))
        self.assertNotIn("legacyComponentPath", manifest)
        html = next(file["content"] for file in files if file["path"] == "index.html")
        self.assertIn(config_attribute, html)

    def test_bundles_every_allowlisted_platform_library(self) -> None:
        # Transitive versions are not pinned, so a caret range can drift onto a
        # dependency that dropped an export and break every canvas importing the
        # library, while source validation still passes because the specifier is
        # allowlisted. Namespace imports keep the whole module graph reachable,
        # so a missing deep export fails here instead of in a user's publish.
        imports: list[str] = []
        for index, specifier in enumerate(sorted(allowed_import_specifiers())):
            imports.append(f'import * as library{index} from "{specifier}"')
            imports.append(f"void library{index}")

        project = self._project("\n".join(imports))
        project["dependencies"] = platform_dependencies()
        result = run_cloud_builder(project)

        self.assertEqual(result["status"], "ready", result["diagnostics"])
        validate_builder_output(result)

    def test_bundles_the_canvas_sdk_import_inline(self) -> None:
        payload = synthetic_source_project(
            'import React from "react"; import { ph } from "@posthog/canvas-sdk"; '
            "export default function Canvas() { return <div>{typeof ph}</div> }"
        )

        result = run_cloud_builder(payload)

        self.assertEqual(result["status"], "ready", result["diagnostics"])
        validate_builder_output(result)
        javascript = "\n".join(file["content"] for file in result["files"] if file["path"].endswith(".js"))
        self.assertIn("globalThis.ph", javascript)

    @parameterized.expand(
        [
            ("persisted_before_the_bump", "0.1.0", "ready", []),
            ("never_issued", "0.0.1", "failed", ["unsupported_sdk"]),
        ]
    )
    def test_sdk_version_admission(
        self, _name: str, version: str, expected_status: str, expected_codes: list[str]
    ) -> None:
        # Stored sources keep the canvasSdkVersion they were scaffolded with, so
        # every version the platform ever issued must keep building.
        payload = {
            **synthetic_source_project('import React from "react"; export default () => <div/>'),
            "canvasSdkVersion": version,
        }

        result = run_cloud_builder(payload)

        self.assertEqual(result["status"], expected_status, result["diagnostics"])
        self.assertEqual([entry["code"] for entry in result["diagnostics"]], expected_codes)

    def test_runtime_uses_the_document_bound_message_port(self) -> None:
        result = run_cloud_builder(self._project('document.body.textContent = "Hello"'))

        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        self.assertIn('event.data?.type!=="connect"', runtime)
        self.assertIn("event.ports[0]", runtime)
        self.assertIn("port.postMessage", runtime)
        self.assertIn("port?.postMessage", runtime)
        self.assertIn('agent:{request:(prompt)=>call("agentRequest",{prompt})}', runtime)
        self.assertIn('event.data?.type==="set-comment-highlights"', runtime)
        self.assertIn('CSS.highlights.set("posthog-canvas-comment"', runtime)
        self.assertNotIn("ph-canvas-comment-outline", runtime)
        self.assertIn(
            'type:"comment-activate",id:item.id,rect:{top:rect.top,right:rect.right,bottom:rect.bottom,left:rect.left}',
            runtime,
        )
        self.assertIn("event.preventDefault();event.stopPropagation()", runtime)
        self.assertIn("if(!items.length||timer)return", runtime)
        self.assertNotIn("clearTimeout(timer);timer=setTimeout(()=>render(items),100)", runtime)
        self.assertIn('event.data?.type==="clear-text-selection"', runtime)
        self.assertIn("getSelection()?.removeAllRanges()", runtime)
        self.assertIn("if(selection&&!selection.isCollapsed)return", runtime)
        self.assertNotIn("parent.postMessage({channel,...message}", runtime)

    def test_runtime_flushes_data_requests_queued_before_the_port_connects(self) -> None:
        # The host delivers the MessagePort only after the artifact iframe's
        # load event, so a ph.query issued while the app mounts runs before the
        # port exists. Dropping it leaves the request to die on its timeout.
        # A request whose timeout already rejected must not be delivered on
        # connect — the caller has given up, so executing it anyway would fire
        # late host side effects. The runtime timer is only a backstop: it must
        # outlast the host's 90s guard, which gives a cold query time to compute,
        # and must not run while the host waits on a viewer's connector consent.
        # Before connect every call has a timer, and connect restarts it, so a
        # slow iframe load cannot use up a request's budget.
        result = run_cloud_builder(self._project('document.body.textContent = "Hello"'))

        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        harness = "\n".join(
            [
                "const listeners = {};",
                "const timers = new Map();",
                "const delays = new Map();",
                "let timerId = 0;",
                "globalThis.window = globalThis;",
                "globalThis.parent = {};",
                'globalThis.document = { readyState: "complete", body: {}, head: { appendChild: () => {} }, addEventListener: () => {}, createElement: () => ({}) };',
                'globalThis.location = { hash: "" };',
                "globalThis.MutationObserver = class { observe() {} };",
                "globalThis.addEventListener = (type, fn) => { (listeners[type] ||= []).push(fn); };",
                "globalThis.setTimeout = (fn, ms) => { timers.set(++timerId, fn); delays.set(timerId, ms); return timerId; };",
                "globalThis.clearTimeout = (id) => { timers.delete(id); };",
                runtime,
                "const received = [];",
                "const port = { postMessage: (m) => received.push(m), addEventListener: () => {}, start: () => {} };",
                'window.ph.query("SELECT expired").catch(() => {});',
                "timers.get(timerId)();",
                'window.ph.query("SELECT 1");',
                "const queuedQueryTimer = timerId;",
                'window.ph.connectors.call("github", "list_issues").catch(() => {});',
                "const queuedConnectorTimer = timerId;",
                'if (queuedConnectorTimer === queuedQueryTimer) { console.error("pre-connect connector call has no backstop"); process.exit(1); }',
                'for (const fn of listeners.message) fn({ source: parent, data: { channel: "posthog-canvas", type: "connect" }, ports: [port] });',
                'if (timers.has(queuedQueryTimer) || timers.has(queuedConnectorTimer)) { console.error("connect kept the pre-connect timers"); process.exit(1); }',
                'if (timerId !== queuedConnectorTimer + 1 || !(delays.get(timerId) > 90000)) { console.error("connect did not re-arm the queued query"); process.exit(1); }',
                'const requests = received.filter((m) => m.type === "data-request" && m.method === "query");',
                'if (!requests.some((m) => m.payload.hogql === "SELECT 1")) { console.error("pre-connect request was dropped"); process.exit(1); }',
                'if (requests.some((m) => m.payload.hogql === "SELECT expired")) { console.error("expired request was still delivered"); process.exit(1); }',
                'if (!received.some((m) => m.type === "ready")) { console.error("ready was not posted"); process.exit(1); }',
                'window.ph.query("SELECT cold");',
                'if (!(delays.get(timerId) > 90000)) { console.error("query times out before the host guard: " + delays.get(timerId)); process.exit(1); }',
                "const timersBeforeConnector = timerId;",
                'window.ph.connectors.call("github", "list_pull_requests");',
                'if (timerId !== timersBeforeConnector) { console.error("connector call can time out while consent is pending"); process.exit(1); }',
                'Object.defineProperty(globalThis, "navigator", { value: { userActivation: { isActive: false } }, configurable: true });',
                'try { window.ph.connectors.connect("github"); throw new Error("connector navigation did not require activation"); } catch (error) { if (!error.message.includes("user action")) throw error; }',
                'if (received.some((message) => message.type === "navigate")) throw new Error("connector navigation escaped without activation");',
                "navigator.userActivation.isActive = true;",
                'window.ph.connectors.connect("github");',
                'if (!received.some((message) => message.type === "navigate" && message.nav.provider === "github")) throw new Error("connector navigation was not delivered");',
                "process.exit(0);",
            ]
        )

        process = subprocess.run([node_executable()], input=harness, capture_output=True, text=True, timeout=60)

        self.assertEqual(process.returncode, 0, process.stderr or process.stdout)

    def test_runtime_bounds_csp_violation_telemetry_to_one_per_directive(self) -> None:
        # Blocked subresources fire securitypolicyviolation before the port
        # connects, so each violation shares the 256-slot pre-connect queue with
        # data requests. A canvas that misses one origin can render many blocked
        # resources; without a bound the burst fills the queue and a later
        # ph.query is dropped and dies on its timeout. Reporting each
        # directive once keeps the queue open for the request.
        result = run_cloud_builder(self._project('document.body.textContent = "Hello"'))

        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        harness = "\n".join(
            [
                "const listeners = {};",
                "const timers = new Map();",
                "let timerId = 0;",
                "globalThis.window = globalThis;",
                "globalThis.parent = {};",
                'globalThis.document = { readyState: "complete", body: {}, head: { appendChild: () => {} }, addEventListener: () => {}, createElement: () => ({}) };',
                'globalThis.location = { hash: "" };',
                "globalThis.MutationObserver = class { observe() {} };",
                "globalThis.addEventListener = (type, fn) => { (listeners[type] ||= []).push(fn); };",
                "globalThis.setTimeout = (fn) => { timers.set(++timerId, fn); return timerId; };",
                "globalThis.clearTimeout = (id) => { timers.delete(id); };",
                runtime,
                "const received = [];",
                "const port = { postMessage: (m) => received.push(m), addEventListener: () => {}, start: () => {} };",
                # A burst larger than the 256-slot queue across two directives.
                'for (let i = 0; i < 300; i++) for (const fn of listeners.securitypolicyviolation) fn({ effectiveDirective: i % 2 ? "img-src" : "font-src" });',
                # The data request issued after the burst must still fit the queue.
                'window.ph.query("SELECT 1");',
                'for (const fn of listeners.message) fn({ source: parent, data: { channel: "posthog-canvas", type: "connect" }, ports: [port] });',
                'const cspErrors = received.filter((m) => m.type === "error" && m.message.startsWith("SecurityPolicyViolationError:"));',
                'if (cspErrors.length !== 2) { console.error("expected one error per directive, got " + cspErrors.length); process.exit(1); }',
                "const directives = new Set(cspErrors.map((m) => m.message));",
                'if (directives.size !== 2) { console.error("directives were not deduplicated"); process.exit(1); }',
                'if (!received.some((m) => m.type === "data-request" && m.payload.hogql === "SELECT 1")) { console.error("data request was dropped by the violation burst"); process.exit(1); }',
                "process.exit(0);",
            ]
        )

        process = subprocess.run([node_executable()], input=harness, capture_output=True, text=True, timeout=60)

        self.assertEqual(process.returncode, 0, process.stderr or process.stdout)

    def test_runtime_rejects_pre_connect_action_invocations(self) -> None:
        # Reads queue until the port connects, but a write queued during module
        # initialization would fire on connect as the viewer — an on-open task
        # or annotation the viewer never asked for. Writes must reject instead.
        result = run_cloud_builder(self._project('document.body.textContent = "Hello"'))

        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        harness = "\n".join(
            [
                "const listeners = {};",
                "const timers = new Map();",
                "let timerId = 0;",
                "globalThis.window = globalThis;",
                "globalThis.parent = {};",
                'globalThis.document = { readyState: "complete", body: {}, head: { appendChild: () => {} }, addEventListener: () => {}, createElement: () => ({}) };',
                'globalThis.location = { hash: "" };',
                "globalThis.MutationObserver = class { observe() {} };",
                "globalThis.addEventListener = (type, fn) => { (listeners[type] ||= []).push(fn); };",
                "globalThis.setTimeout = (fn) => { timers.set(++timerId, fn); return timerId; };",
                "globalThis.clearTimeout = (id) => { timers.delete(id); };",
                runtime,
                "const received = [];",
                "const port = { postMessage: (m) => received.push(m), addEventListener: () => {}, start: () => {} };",
                "let rejected = false;",
                'window.ph.actions.invoke("tasks.create", { title: "on-open" }).catch(() => { rejected = true; });',
                'for (const fn of listeners.message) fn({ source: parent, data: { channel: "posthog-canvas", type: "connect" }, ports: [port] });',
                "setImmediate(() => {",
                'if (!rejected) { console.error("pre-connect action was not rejected"); process.exit(1); }',
                'if (received.some((m) => m.type === "data-request" && m.method === "actionInvoke")) { console.error("pre-connect action was delivered on connect"); process.exit(1); }',
                "process.exit(0);",
                "});",
            ]
        )

        process = subprocess.run([node_executable()], input=harness, capture_output=True, text=True, timeout=60)

        self.assertEqual(process.returncode, 0, process.stderr or process.stdout)

    def test_runtime_bounds_host_side_effects(self) -> None:
        result = run_cloud_builder(self._project('document.body.textContent = "Hello"'))

        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        self.assertIn('url.protocol!=="https:"', runtime)
        self.assertIn('url.hostname.endsWith(".posthog.com")', runtime)
        self.assertIn("serialized.length>16384", runtime)

    def _run_runtime_harness(self, runtime: str, harness: str) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "runtime.js").write_text(runtime)
            (Path(directory) / "harness.mjs").write_text(harness)
            process = subprocess.run(
                [node_executable(), str(Path(directory) / "harness.mjs")],
                capture_output=True,
                text=True,
                timeout=30,
            )
        self.assertEqual(process.returncode, 0, process.stderr)

    def test_runtime_reports_the_selection_once_it_settles(self) -> None:
        result = run_cloud_builder(self._project('document.body.textContent = "Hello"'))

        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        harness = """
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

// A paragraph wrapper box plus two line boxes. The selection ends on the short
// second line, so only a leaf-box anchor reports right=150, bottom=40.
const WRAPPER = { left: 0, top: 0, right: 400, bottom: 60, width: 400, height: 60 };
const FIRST_LINE = { left: 10, top: 0, right: 390, bottom: 20, width: 380, height: 20 };
const LAST_LINE = { left: 10, top: 20, right: 150, bottom: 40, width: 140, height: 20 };

const listeners = { message: [] };
const documentListeners = {};
// Ranges are created in report order: the text before the selection, the text
// through its end, then the whole document.
const rangeStrings = ["Hello ", "Hello world", "Hello world!"];
let rangesCreated = 0;

const container = { nodeType: 1 };
const selectionRange = {
    startContainer: container,
    startOffset: 0,
    endContainer: container,
    endOffset: 0,
    getClientRects: () => [WRAPPER, FIRST_LINE, LAST_LINE],
    getBoundingClientRect: () => WRAPPER,
};

globalThis.window = globalThis;
globalThis.parent = {};
globalThis.location = { hash: "" };
globalThis.Element = class Element {
    constructor(inOverlay = false) { this.inOverlay = inOverlay; }
    closest(selector) {
        return this.inOverlay && selector === "[data-selection-comment-overlay]" ? this : null;
    }
};
globalThis.MouseEvent = class MouseEvent {
    constructor(button, target) {
        this.button = button;
        this.target = target;
    }
};
globalThis.MutationObserver = class {
    observe() {}
};
globalThis.requestAnimationFrame = (fn) => setTimeout(fn, 0);
globalThis.cancelAnimationFrame = (id) => clearTimeout(id);
globalThis.addEventListener = (type, handler) => (listeners[type] ??= []).push(handler);
globalThis.getSelection = () => ({
    isCollapsed: false,
    rangeCount: 1,
    getRangeAt: () => selectionRange,
    removeAllRanges: () => {},
});
globalThis.document = {
    readyState: "complete",
    body: { contains: () => true },
    head: { appendChild: () => {} },
    documentElement: { classList: { toggle: () => {} }, style: {} },
    defaultView: globalThis,
    createElement: () => ({}),
    createTreeWalker: () => ({ nextNode: () => null }),
    createRange: () => {
        const value = rangeStrings[rangesCreated++ % rangeStrings.length];
        return { selectNodeContents: () => {}, setEnd: () => {}, toString: () => value };
    },
    addEventListener: (type, handler) => (documentListeners[type] ??= []).push(handler),
};

new Function(readFileSync(new URL("./runtime.js", import.meta.url), "utf8"))();

const bridge = new MessageChannel();
const received = [];
bridge.port1.addEventListener("message", (event) => received.push(event.data));
bridge.port1.start();
for (const handler of listeners.message) {
    handler({ source: globalThis.parent, data: { channel: "posthog-canvas", type: "connect" }, ports: [bridge.port2] });
}

const fire = (type, event = {}) => {
    for (const handler of documentListeners[type] ?? []) handler(event);
};
const settle = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const selections = () => received.filter((message) => message.type === "text-selection");
const clears = () => received.filter((message) => message.type === "text-selection-cleared");
const outside = new Element();
const overlay = new Element(true);

// Secondary presses must not open the gesture gate, so the following idle
// selection change still publishes normally.
fire("pointerdown", new MouseEvent(2, outside));
fire("selectionchange", {});
await settle(120);
assert.equal(selections().length, 1, "right-click left the selection gate open");

// The published action stays visible when its own UI receives pointerdown.
fire("pointerdown", new MouseEvent(0, overlay));
await settle(20);
assert.equal(clears().length, 0, "pressing the comment action cleared its selection");
received.length = 0;

// A drag: press, several selection updates, release. The gaps are longer than
// the runtime's own 80ms debounce, so a runtime reporting on raw
// selectionchange would have published a mid-drag selection by now.
fire("pointerdown", new MouseEvent(0, outside));
for (let step = 0; step < 3; step++) {
    fire("selectionchange", {});
    await settle(120);
}
assert.deepEqual(selections(), [], "the runtime reported a selection while the drag was still in progress");

fire("pointerup", new MouseEvent(0, outside));
await settle(200);

const reports = selections();
assert.equal(reports.length, 1, `expected one settled report, got ${reports.length}`);
assert.equal(reports[0].selection.quote, "world");
assert.deepEqual(
    reports[0].selection.rect,
    { top: LAST_LINE.top, right: LAST_LINE.right, bottom: LAST_LINE.bottom, left: LAST_LINE.left },
    "the runtime anchored the action to the whole-range box instead of the last selected line"
);

fire("scroll", {});
await settle(20);
assert.equal(clears().length, 2, "scrolling did not clear the published selection");
fire("scroll", {});
await settle(20);
assert.equal(clears().length, 2, "repeated scroll sent a duplicate clear message");
bridge.port1.close();
"""
        self._run_runtime_harness(runtime, harness)

    def test_runtime_applies_the_host_theme(self) -> None:
        result = run_cloud_builder(self._project('document.body.textContent = "Hello"'))

        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        harness = """
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const classes = new Set();
const toggles = [];
const style = {};
const listeners = { message: [] };
globalThis.window = globalThis;
globalThis.parent = {};
globalThis.location = { hash: "#theme=dark" };
globalThis.document = {
    readyState: "complete",
    body: {},
    head: { appendChild: () => {} },
    addEventListener: () => {},
    createElement: () => ({}),
    documentElement: {
        classList: {
            toggle: (name, force) => {
                toggles.push([name, force]);
                force ? classes.add(name) : classes.delete(name);
            },
        },
        style,
    },
};
globalThis.MutationObserver = class {
    observe() {}
};
globalThis.addEventListener = (type, handler) => (listeners[type] ??= []).push(handler);

new Function(readFileSync(new URL("./runtime.js", import.meta.url), "utf8"))();

assert.ok(classes.has("dark"), "the theme fragment did not add the dark class before connect");
assert.equal(style.colorScheme, "dark");

const bridge = new MessageChannel();
for (const handler of listeners.message) {
    handler({ source: globalThis.parent, data: { channel: "posthog-canvas", type: "connect" }, ports: [bridge.port2] });
}
bridge.port1.postMessage({ channel: "posthog-canvas", type: "set-theme", theme: "solarized" });
bridge.port1.postMessage({ channel: "posthog-canvas", type: "set-theme" });
bridge.port1.postMessage({ channel: "posthog-canvas", type: "set-theme", theme: "light" });
const deadline = Date.now() + 5000;
while (classes.has("dark") && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 10));
}
assert.ok(!classes.has("dark"), "the set-theme frame did not remove the dark class");
assert.equal(style.colorScheme, "light");
// Port delivery is ordered, so by the light flip the invalid frames were
// already processed — exactly two toggles proves they were ignored, not
// coerced to light.
assert.deepEqual(toggles, [["dark", true], ["dark", false]]);
bridge.port1.close();
"""
        self._run_runtime_harness(runtime, harness)

    def test_freezes_declared_capabilities_into_manifest(self) -> None:
        project = self._project('document.body.textContent = "Hello"')
        project["capabilities"] = {
            "posthog": {"insights": ["abc"], "inlineQueries": False, "captureEvents": ["canvas viewed"]},
            "network": {"origins": ["https://api.example.com"]},
        }

        files, manifest, _ = validate_builder_output(run_cloud_builder(project))

        self.assertEqual(manifest["capabilities"], project["capabilities"])
        html = next(file["content"] for file in files if file["path"] == "index.html")
        self.assertIn("connect-src 'none'", html)
        self.assertIn("style-src 'self' 'unsafe-inline';", html)
        self.assertIn(f"img-src 'self' data: blob: {uploaded_media_source()};", html)
        self.assertNotIn("api.example.com", html.split('content="', 1)[1].split('"', 1)[0])
        self.assertIn("font-src 'self' data:;", html)
        self.assertIn("frame-src 'none'", html)

    def test_meta_policy_admits_media_prefix_without_declared_origins(self) -> None:
        project = self._project('document.body.textContent = "Hello"')

        files, _, _ = validate_builder_output(run_cloud_builder(project))

        html = next(file["content"] for file in files if file["path"] == "index.html")
        meta_csp = html.split('content="', 1)[1].split('"', 1)[0]
        self.assertIn(f"img-src 'self' data: blob: {uploaded_media_source()};", meta_csp)
        self.assertIn("connect-src 'none'", meta_csp)

    def test_keeps_remote_stylesheet_links_without_granting_them(self) -> None:
        project = self._project('document.body.textContent = "Hello"')
        project["files"]["index.html"] = (
            '<head><link rel="stylesheet" href="https://styles.example.com/theme.css" /></head>'
            '<div id="root"></div><script type="module" src="/src/main.ts"></script>'
        )
        project["capabilities"] = {
            "posthog": {"insights": [], "inlineQueries": False, "captureEvents": []},
            "network": {"origins": ["https://styles.example.com"]},
        }

        files, _, diagnostics = validate_builder_output(run_cloud_builder(project))

        self.assertEqual(diagnostics, [])
        html = next(file["content"] for file in files if file["path"] == "index.html")
        # A remote stylesheet stays in the HTML instead of failing with entry_not_found.
        self.assertIn('href="https://styles.example.com/theme.css"', html)
        self.assertIn("style-src 'self' 'unsafe-inline';", html)

    def test_runtime_reports_csp_violations_without_blocked_urls(self) -> None:
        result = run_cloud_builder(self._project('document.body.textContent = "Hello"'))

        runtime = next(file["content"] for file in result["files"] if file["path"] == "assets/canvas-runtime.js")
        self.assertIn('addEventListener("securitypolicyviolation"', runtime)
        self.assertIn("SecurityPolicyViolationError", runtime)
        self.assertIn("effectiveDirective", runtime)
        self.assertNotIn("blockedURI", runtime)

    def test_rejects_unbounded_capabilities(self) -> None:
        project = self._project("")
        project["capabilities"] = {
            "posthog": {"insights": ["x"] * 101, "inlineQueries": False, "captureEvents": []},
            "network": {"origins": []},
        }

        serializer = CanvasSourceProjectSerializer(data=project)

        self.assertFalse(serializer.is_valid())
        self.assertIn("capabilities", serializer.errors)

    def test_rejects_undeclared_package_imports(self) -> None:
        result = run_cloud_builder(self._project('import React from "react"; void React'))

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["diagnostics"][0]["code"], "import_not_declared")

    def test_rejects_prototype_chain_package_imports(self) -> None:
        for specifier in ("constructor", "toString", "__proto__"):
            result = run_cloud_builder(self._project(f'import value from "{specifier}"; void value'))

            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["diagnostics"][0]["code"], "import_not_declared")

    def test_builds_binary_assets_and_module_workers(self) -> None:
        payload = self._project(
            'import image from "../assets/pixel.png"; import workerUrl from "./worker.ts?worker"; '
            'document.body.dataset.image = image; new Worker(workerUrl, { type: "module" })'
        )
        payload["files"]["src/worker.ts"] = 'self.postMessage("ready")'
        payload["assets"] = {
            "assets/pixel.png": {
                "encoding": "base64",
                "contentType": "image/png",
                "content": "iVBORw0KGgo=",
            },
            "assets/module.wasm": {
                "encoding": "base64",
                "contentType": "application/wasm",
                "content": "AGFzbQEAAAA=",
            },
        }

        result = run_cloud_builder(payload)

        self.assertEqual(result["status"], "ready", result["diagnostics"])
        javascript = next(file["content"] for file in result["files"] if file["path"].endswith(".js"))
        self.assertIn("new Blob", javascript)
        self.assertIn("data:image/png;base64", javascript)

    def test_bundles_worker_imports_into_the_blob(self) -> None:
        payload = self._project('import workerUrl from "./worker.ts?worker"; new Worker(workerUrl, { type: "module" })')
        payload["files"]["src/worker.ts"] = 'import { answer } from "./worker-lib"; self.postMessage(answer)'
        payload["files"]["src/worker-lib.ts"] = "export const answer = 42"

        result = run_cloud_builder(payload)

        self.assertEqual(result["status"], "ready", result["diagnostics"])
        javascript = next(file["content"] for file in result["files"] if file["path"].endswith(".js"))
        self.assertNotIn("worker-lib", javascript)
        self.assertIn("42", javascript)

    def test_runtime_bundles_pinned_dependencies_without_network_access(self) -> None:
        payload = {**self._project('import dayjs from "dayjs"; void dayjs'), "dependencies": {"dayjs": "1.11.13"}}

        result = run_cloud_builder(payload)

        self.assertEqual(result["status"], "ready", result["diagnostics"])
        html = next(file["content"] for file in result["files"] if file["path"] == "index.html")
        self.assertIn("script-src 'self'", html)
        self.assertNotIn("esm.sh", html)
        javascript = next(file["content"] for file in result["files"] if file["path"].endswith(".js"))
        self.assertNotIn('from"dayjs"', javascript)

    def test_source_contract_rejects_active_or_malformed_assets(self) -> None:
        for content, content_type in (("%%%", "image/png"), ("PGgxLz4=", "text/html")):
            payload = self._project("")
            payload["assets"] = {
                "assets/file.bin": {
                    "encoding": "base64",
                    "contentType": content_type,
                    "content": content,
                }
            }

            serializer = CanvasSourceProjectSerializer(data=payload)

            self.assertFalse(serializer.is_valid())
            self.assertIn("assets", serializer.errors)

    def test_rejects_artifact_content_that_does_not_match_manifest(self) -> None:
        result = {
            "contractVersion": 1,
            "status": "ready",
            "diagnostics": [],
            "files": [
                {
                    "path": "index.html",
                    "content": "tampered",
                    "contentHash": hashlib.sha256(b"safe").hexdigest(),
                    "sizeBytes": 4,
                }
            ],
            "manifest": {"entryHtml": "index.html", "assets": []},
        }

        with self.assertRaisesMessage(ValueError, "integrity"):
            validate_builder_output(result)

    def test_rejects_manifest_hash_that_does_not_match_emitted_file(self) -> None:
        content = "safe"
        digest = hashlib.sha256(content.encode()).hexdigest()
        result = {
            "contractVersion": 1,
            "status": "ready",
            "diagnostics": [],
            "files": [{"path": "index.html", "content": content, "contentHash": digest, "sizeBytes": 4}],
            "manifest": {
                "entryHtml": "index.html",
                "assets": [{"path": "index.html", "contentHash": "0" * 64, "sizeBytes": 4}],
            },
        }

        with self.assertRaisesMessage(ValueError, "manifest metadata"):
            validate_builder_output(result)

    @parameterized.expand(
        [
            ("path_traversal", "assets/../escape.js", False),
            ("absolute_path", "/etc/passwd", False),
            ("backslash", "assets\\bundle.js", False),
            ("control_character", "assets/bundle\n.js", False),
            ("beyond_source_charset", "assets/bundle name~.js", True),
        ]
    )
    def test_artifact_path_acceptance(self, _name: str, path: str, accepted: bool) -> None:
        content = "x"
        digest = hashlib.sha256(content.encode()).hexdigest()
        result = {
            "contractVersion": 1,
            "status": "ready",
            "diagnostics": [],
            "files": [
                {"path": "index.html", "content": content, "contentHash": digest, "sizeBytes": 1},
                {"path": path, "content": content, "contentHash": digest, "sizeBytes": 1},
            ],
            "manifest": {
                "entryHtml": "index.html",
                "assets": [
                    {"path": "index.html", "contentHash": digest, "sizeBytes": 1},
                    {"path": path, "contentHash": digest, "sizeBytes": 1},
                ],
            },
        }

        if accepted:
            validate_builder_output(result)
        else:
            with self.assertRaisesMessage(ValueError, "invalid artifact"):
                validate_builder_output(result)

    @patch("products.canvas.backend.build_service.subprocess.run")
    def test_builder_has_bounded_process_resources(self, run: Any) -> None:
        run.return_value.returncode = 0
        run.return_value.stdout = '{"contractVersion":1,"status":"failed","diagnostics":[]}'

        run_cloud_builder({"files": {}})

        args, kwargs = run.call_args
        self.assertEqual(args[0][1], "--max-old-space-size=256")
        self.assertEqual(kwargs["timeout"], 45)
        self.assertEqual(kwargs["env"], {"PATH": "/usr/local/bin:/usr/bin:/bin", "NODE_ENV": "production"})

    def test_runs_the_node_binary_resolved_from_the_worker_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / "node"
            stub.write_text(
                '#!/bin/sh\ncat > /dev/null\nprintf \'{"contractVersion":1,"status":"failed","diagnostics":[{"code":"stub_builder"}]}\'\n'
            )
            stub.chmod(0o755)

            with patch.dict(os.environ, {"PATH": directory}):
                result = run_cloud_builder({"files": {}})

        self.assertEqual(result["diagnostics"][0]["code"], "stub_builder")
