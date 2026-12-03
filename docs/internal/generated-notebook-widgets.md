# Generated notebook widgets

Notebooks can generate interactive widgets from instructions and the notebook's SQL and Python dataframe context.

Generated widgets are in beta. Generation uses PostHog AI credits based on model token costs plus a 20% markup, including security review and retries.
The insert menu, notebook widget toolbar, generation dialog, and reusable widget page show a **BETA** label.
Before generating, improving, or regenerating a widget, the form says "Generation uses PostHog AI credits".
The ungenerated widget preview includes a model selector directly above **Generate widget**, synchronized with the model in the edit panel.
The notebook edit panel and reusable widget page show the selected version's estimated generation charge as a small USD amount beside the version controls.
The info tooltip explains that the estimate includes all model requests in that successful generation job.
Costs come from recorded gateway usage and include the same markup as PostHog AI credit billing; final credits can differ because billing rounds aggregated usage.
Older versions and generations without available usage records do not show a cost.
The estimate does not include separate failed or canceled generation jobs, or notebook compute.

## Controls inside a notebook widget

In an editable notebook, open a widget’s settings and select **Variables this widget can change**. After you approve the build, the widget can read those variables and propose changes. The preview shows the variable and exact proposed value. It displays whitespace and non-ASCII characters using escape sequences and shows the character count for text. Choose **Apply to notebook** to save it for everyone with notebook access and rerun the dependent SQL and Python cells in dependency order. The notebook’s cell runner requires the affected cells to be available in the editor.

Generate or improve the widget with a request such as “Add a lookback slider that changes the notebook variable weeks.” A live widget subscribes to its dataframes with `ph.watchFrame(name, onFrame, onError)`. It subscribes to a variable with `ph.watchInput(name, onValue)` and changes it with `await ph.setInput(name, value)`. The optional fourth argument to `ph.watchFrame` accepts `{ onLoadingChange }` so the widget can show progress alongside the affected result. Both subscriptions return cleanup functions for React effects. Data updates preserve the widget’s local state. Older generated builds can be rebuilt to use subscriptions.

## Notebook apps and variables

### Canvas apps

With the notebook app builder enabled, choose **Create app** on a notebook to save its first canvas draft. The generated design lives in the app layout alongside the notebook content. Creating or improving it does not append a Widget cell. The notebook keeps the queries, variables, and analysis that supply the app's data.

Describe a new canvas under **Build an app with AI** and choose **Generate or improve app**. After its first version is generated, the prompt changes to **Ask AI to change this app**. Notebook grids use the change prompt even before cards are added. Opus 5.5 generates the first React version or edits the draft's current source using the selected dataframe schemas. Saving changes to the draft keeps your unsent prompt. Choose **Ask AI about notebook data** for requests that need changes to queries, variables, or other cells. PostHog AI and external MCP agents edit the same saved app root.

Expand **App data and controls** to choose the native SQL dataframes the app can read and the variables viewers can change. Preview uses the viewer's query permissions and separate input values. Review and publish when the app is ready. Publishing freezes the generated version as well as the notebook sources and defaults. Later design edits stay in the draft until republished; restoring a release also restores its generated version.

The **App type** selector at the top of the builder switches between **Interactive canvas** and **Notebook grid**. Interactive canvas builds a full-page app from a prompt; Notebook grid arranges notebook cells into cards and tabs. Switching replaces the draft layout after confirmation, keeping notebook content and input controls. Use **Edit history → Undo** to restore the previous design. Existing apps that reference a notebook Widget cell still work, and inline notebook widgets remain available.

Each export binds a widget slot to one SQL cell ID, including when the slot has a different name from its source dataframe. The source and its dependencies must be native SQL cells. Write a final projection containing just the columns the canvas needs. The published URL requires notebook access. Published exports keep their source cell and approved run even if the draft renames, removes, or rebinds that source. Review changed draft exports before publishing again.

Canvas apps require direct dataframe bindings. Move any existing widget Hog transformation into its SQL source before using that widget as a canvas. Publication checks each exported source's columns and types against the selected generated version. If the schema changes, generate a new app version before publishing.

Controls live inside the canvas. A generated React component can subscribe to an input with `ph.watchInput(name, callback)` and change its viewer-local value with `ph.setInput(name, value)`. Each selected variable also has a built-in control when the React source does not supply one. Subscribe to each result with `ph.watchFrame(slot, onFrame, onError)` and return its unsubscribe function from the React effect. The notebook host reruns changed queries and sends updates to the affected slots. The iframe stays mounted so focus, selected tabs, and other local state survive. Regenerate older one-shot widgets to subscribe to changes.

The canvas includes auto-update, manual apply, refresh, and retry controls. Older artifacts remain runnable and use external controls when they lack the built-in toolbar. Slow queries show progress inside the app while its last results remain visible. For a custom data toolbar, subscribe with `ph.watchRefresh(listener)` from a React effect and return its unsubscribe function. The listener receives `{ auto, busy, dirty, failed }`. Call `ph.setAutoRefresh(boolean)` to change modes and `ph.refresh()` to apply pending inputs or refresh current results. These commands acknowledge the request; observe the next state for completion. The built-in toolbar returns when the last subscriber unmounts.

For agent authors, a canvas root uses `kind: "widget"` and a stable `node_id` beginning with `app-widget-`. Save it in `app_draft` before generating with that ID. The generation tool's optional `dataframes` parameter limits the schemas the generator sees, including when improving a widget that previously used more sources. The layout's `canvas_exports` list separately limits data delivered to the running app. An empty list grants no data at either step. Existing grid apps retain their own layout and widget behavior.

Drag the bottom-right corner of an app card to resize it. In **Component settings**, you can also adjust **Width** in grid columns and enter a **Height** in pixels. Clear the height to restore automatic sizing. Publishing includes these sizes in the app release.

To filter on several values, add a **List of text** notebook variable, then bind an app input to it. Choose **Multi-select dropdown** and enter one option per line. The variable holds the selected strings, including an empty list when cleared. For a variable named `regions`, use `WHERE region IN {regions}` in a native SQL cell. To show all regions when the selection is empty, use `WHERE empty({regions}) OR region IN {regions}`. A Python cell receives `regions` as a list.

In a canvas, a list's built-in text control accepts a JSON array, such as `["New York, NY", "London"]`, so commas within values remain intact. Clearing a date sets its value to null. Query dropdowns update their choices when the source query refreshes, keep unavailable selections visible, and offer **Clear selection**.

Choose **Dropdown from query** to fill an input from a native SQL cell. Select the cell and the column that contains the choices. The cell can stay off the app canvas. Reference another input in its SQL to create cascading choices. The dropdown shows up to 100 distinct values from the available rows. A viewer can replace or clear a selection that falls outside the refreshed choices.

**Preview** opens the draft with a separate set of inputs. Authors can filter results and switch tabs as a viewer would. Returning to the builder discards those preview inputs and preserves the notebook defaults. Expand **Data dependencies** in the publication checks to inspect output dataframes and open their source cells. Widget previews read the same declared source dataframes as published apps.

Choose **Review and publish** to check the sources and default inputs against the draft layout. The preview lists missing sources, failed or stale calculations, and outputs still waiting to save. For a widget it follows the selected version’s mapped dataframe inputs, including cells outside the layout. **Run all** refreshes the notebook’s calculations from the draft preview. Exported SQL sources save their completed results even when they have no visible card. The preview checks them again after the notebook saves. Undoing or redoing a layout change opens a fresh preview of that layout.

Python cells can look up any notebook variable at runtime. Changing any default requires a new run for Python outputs in the app and results that depend on them. DuckDB cells need a new run when one of their bound parameters changes. Older single-cell results without an input snapshot may need one new run before publication.

**Publish release** captures the layout, source markdown, title, input defaults, saved run references, and bounded previews. The oldest displayed calculation's completion time records how fresh those results were when published. A failed check keeps the previous release available. Each notebook keeps its current and previous releases. **Restore previous release** in the preview restores its sources and results while preserving the editable draft. Apps published before releases existed continue to resolve against their notebook until republished.

The app builder requires `notebook-app-builder`. When the notebook API cannot resolve the flag locally, it checks the flag service and reuses the result for that user and project for 30 seconds. An app can display the notebook's generated Widget cells alongside standard charts, calculated metrics, text, and variable inputs.

Choose **Create app** beside the notebook title to build a layout from text, inputs, and notebook cells. Choose **App builder** to edit an existing app.

On the notebooks index, **Build an app** opens the template chooser on the list page. No notebook is created until you choose **Blank slate** or save a configured **Feature launch review** template. Closing the chooser leaves the list unchanged. **App settings** in the overflow menu opens the title, description, width, and app data controls for either presentation. The canvas full-screen control sits in its top-right corner.

Local and self-hosted installations can enable the builder with `notebook-app-builder` in `PERSISTED_FEATURE_FLAGS`. The browser and backend honor that setting; cloud installations still evaluate the project rollout.

Generated canvas charts can use the platform's editable wrappers. Import React and Recharts, then declare `const { Chart, Metric } = ph.notebookComponents(React, Recharts)` outside the component. A `Chart` takes a stable `id`, `title`, `data` (objects), `xKey`, `yKey`, and `kind` (`line` or `bar`). A `Metric` takes a stable `id`, `title`, and numeric `value`. Optional `color`, `numberFormat`, and `showLegend` set initial appearance. IDs use letters, numbers, underscores, and hyphens, with at most 80 characters.

In the app builder, the **Edit appearance** pencil icon in the top-right corner of each wrapper opens an editor for its title, color, number format, or legend. The editor runs outside the generated app; **Apply** saves only fields you changed, so other fields still follow generated values and viewer inputs. **Reset to generated values** removes all overrides for that chart. The editor remains inside the canvas in full-screen mode. Percent formatting expects a fraction: `0.25` displays as `25%`. The wrappers share theme colors through `ph.notebookTheme`. These changes update the preview without running queries or generating code, and follow the draft's undo, save, and publication flow. Up to 64 overrides are saved per app. Switching to a different canvas clears its overrides; undo restores them. Published viewers see the approved settings and cannot edit them. Existing generated code must adopt these wrappers before it supports appearance editing; arbitrary React elements do not gain controls automatically.

To review a rollout, choose **Start from a template** in an empty app, or **Add from template…** under **More app actions** in a populated app. Choose **Feature launch review**, a project flag and value, and either two events or a funnel from the notebook. **Save to draft** adds the flag, an adoption funnel, and a recordings playlist. In a populated app they appear on a new tab.

The built-in template produces ordinary app components linked to notebook cells. Select a component in the builder to change its title, width, or tab. Choose **Open source cell** to edit the underlying notebook content. Editors can also refine the draft with **Ask AI**. Choose **Review and publish** when it is ready for viewers.

The first funnel step requires the selected flag value on the event. When you reuse a funnel, that value replaces any existing event filter for the same flag on its first step. Funnels that count people, groups, or unique sessions offer **View drop-off recordings** for actors who dropped off at the last step. The separate playlist shows recordings with the flag value over the funnel's date range, including for funnels with custom aggregations. A funnel built from two events uses the last 30 days. An existing funnel without a start date uses the last seven days.

In published grid apps, generated widgets read approved dataframe snapshots through `ph.readFrame`. To expose the app’s viewer-local control values to these widgets, create a one-row SQL dataframe, for example `SELECT {region} AS region, {weeks} AS weeks, {target} AS target`, and ask the widget to read that frame alongside the analytical results. The analytical cells must use the same variables for filtering and calculations. Run these cells before generation so their schemas are available.

SQL inputs read the completed query's cached rows, rather than only its saved preview. Follow `nextOffset` to read subsequent pages and check `truncated` before presenting totals. Reaching the SQL result-cache ceiling marks the frame as truncated; aggregate large datasets in the notebook before passing them to a widget. Expired SQL results require rerunning the source cell.

Each visitor to a published app starts with its published defaults. Changing an input updates affected native HogQL outputs for that browser view using the visitor's query permissions. Selecting a point on a SQL line or bar chart can set the input named by its x-axis column. Turn off **Auto-update results** to apply several changes together. A failed refresh keeps the last successful outputs visible. Widgets bound to native HogQL dataframes receive up to 5,000 filtered rows. Before publishing, run each bound source with the published defaults, including sources outside the layout. A filtered widget checks its pinned run and schema even after the saved query rows expire. Python, directly connected SQL and saved insights retain their published results.

For an editable table, declare one **List of text** variable per column. Add an input to the app, choose its first variable, set **Control** to **Editable table**, and select any additional columns. Viewers can edit values, add rows and remove rows. **Apply changes** updates every column together. SQL cells can pair column arrays with `arrayZip({segment}, {target})`, and Python cells can use `zip(segment, target)` when the notebook runs. Shorter column defaults display empty cells so rows stay aligned.

Select a SQL cell in the app builder and choose **Set an input on selection**. Choose the result column, the published input to set, and an optional destination tab. Readers can select a table cell or a point on a line or bar chart. Charts expose the selected x-axis value. A Hog condition can use `value`, `row`, and `inputs`, for example `row.signups > 0 and inputs.include_trials`. The app evaluates the condition in the reader’s browser when they select a result.

Choose **Copy view link** in a published app to share its active tab and applied inputs. The link opens in the original project and uses the recipient’s permissions. Referenced inputs or tabs that have since been removed fall back to the current release.

Choose **Saved views** to name the current tab and applied filters. Your views appear here and in your project’s **Starred** items. Open a saved view in a new tab or remove it when you no longer need it.

When you publish a SQL result, the app keeps up to 300 cached rows. Published results share an 8 MiB limit per release. If the original query cache expired before publication or a result exceeds the remaining space, the viewer shows the saved first page and labels it as partial. Reading these rows requires access to the notebook, queries, and any connected data source.

Choose **Date range** on an input bound to a date variable and choose a second date variable for the end. In a query, reference the two variables as the lower and upper bounds. Each viewer can change or clear either date.

In the notebook editor, inputs change the shared notebook variables. A widget becomes stale when one of its SQL or Python inputs, including upstream dependencies, becomes stale. A successful notebook run refreshes the widget's preview with the latest dataframe snapshots. If Run all fails or is interrupted after one of the widget's source cells succeeds, the preview still refreshes when all its inputs are current. Individual source-cell runs refresh the widget once its dependencies are current. This does not change the selected widget version or grant preview approval for generated code.

PostHog AI and MCP agents use the `building-notebook-apps` skill to compose source cells, variables, widget generation or reusable-widget bindings, and the app layout. An open app picks up the agent's source edits after the current notebook load finishes, provided the notebook has no unsaved local edits. Agents must inspect actual results, verify controls with a different value, and report unfinished runs, generation, or preview approval. Static app text is explanatory; live totals and rates belong in calculated cells or dataframe-backed widgets.

Python and connected SQL outputs initially show their saved results. **Run Python for me** and **Run query for me** evaluate the published source and its dependencies with the viewer’s current inputs. Apps created before release snapshots were available need to be published again to enable calculations. The Python sandbox is private to one execution and closes when it finishes. Connected queries use the viewer’s source permissions. Runs accept up to 20 cells, 500 source rows and 512 KiB per result. Native SQL uses each direct adapter’s read-only checks and accepts queries without notebook variable placeholders. PostgreSQL app queries also reject calls that change session settings or cancel other sessions. For PostgreSQL identifiers with accents or other Unicode characters, write the characters directly in double quotes, such as `"région"`. Organization-wide native grants are unavailable in viewer compute. Saved insights retain their published results. Private results stay available when switching app tabs. A Python cell can return its named dataframe or end with a dataframe expression. Use a SQL cell to supply data from PostHog to Python. A SQL output that depends on Python also offers **Run query for me**.

## Dashboard widgets

Choose **Add to dashboard** from a generated widget's notebook menu to save its selected version, input mappings, and completed dataframe results.
Generated notebook widgets must be enabled.
The selected widget version must have an available preview before the menu offers **Add to dashboard**.
Notebook widgets are added from the notebook, rather than the dashboard's generic widget picker.
Search the dashboard picker by name, description, or creator to find a destination.
Each option shows its description and creator, and marks pinned dashboards.
Dashboards without edit access cannot be selected.
Each snapshot holds up to 5,000 rows per dataframe and 8 MiB in total. Adding a widget fails if any required result has expired or cannot be fully captured within these limits.
Opening a dashboard reads these saved rows without starting notebook compute. Each viewer still needs access to the source notebook, queries, and connected data sources, and must consent to the exact generated build before it reads data.
Public dashboards show a placeholder instead of notebook results.
The widget fills the dashboard tile below its header.
Use the tile's **…** menu to open the notebook, refresh its results, view source, or check the saved time, automated review, and build ID.

**Refresh from notebook** runs the saved notebook's data cells in document order through the backend notebook runner.
Dashboard refresh opts into running prepared embedded insights alongside SQL and Python cells with `include_prepared_insights=true`.
This option requires generated notebook widgets to be enabled. Ordinary **Run all** still runs SQL and Python cells only.
Insights without a prepared dataframe query cannot supply widget inputs.
Refresh keeps the existing results visible and replaces the snapshot only after every cell and the new capture succeed.
The snapshot and dashboard tile are saved together. A refused dashboard save leaves no new snapshot, and a stale refresh cannot overwrite a newer snapshot.
Refresh continues when the dashboard tab is hidden. Keep the dashboard open until the refresh finishes: closing it before publication leaves the previous snapshot in place and does not stop the backend notebook run.
Dashboard refresh can execute up to 50 cells, including prepared insights. Display-only insights do not count toward this limit.
If source runs were deleted, snapshot metadata remains available so the widget can be refreshed, but saved rows cannot be read until source authorization can be checked again.
Snapshot creation allows 10 requests per hour per credential or user. Refresh publication uses a separate limit of 60 requests per hour.
A daily cleanup removes snapshots created more than seven days ago if no active dashboard tile references them. Copies on other dashboards keep their shared snapshot.
Dashboard date ranges and filters do not change notebook variables. Refresh uses the notebook's saved variables and can incur Python compute charges.
The dashboard keeps the selected generated version; generating a new version in the notebook does not replace dashboard widgets.

## Notebook previews

- Generation runs as a durable background job. The notebook shows its phase, elapsed time, cancellation, and terminal errors. Queued jobs stop immediately when canceled.
- Failed jobs expose a stable error code and the failed source-generation, security-review, or publishing phase. AI request logs include upstream status and request IDs when available.
- Source generation and security review send Claude requests through the native Anthropic Messages format in both local and cloud environments.
- Successful source, generated titles, prompts, models, dataframe contracts, and security reviews are stored as immutable versions.
- People can inspect history and source, request source changes, restore an earlier version, improve the current widget, or regenerate it.
- A new widget uses “Create an interactive visualization of the data in this notebook” when its instruction field is left empty.
- Running a widget re-runs only its connected SQL and Python data cells in dependency order. It reloads the existing preview without generating a new version.
- A fast model reviews the exact generated source before Canvas publishes it. A review failure stops publication.
- A preview without dataframe inputs runs immediately when its automated review found no potential issues. Previews with dataframe access, flagged reviews, and legacy unreviewed versions require exact-build consent at a gate that links to the source.
- Every ready build exposes the SHA-256 of its frozen Canvas artifact manifest. Choosing “Run widget” at a gate records consent for that exact hash. A later gated build with different artifact contents requires a new decision. A build with identical contents reuses the earlier consent.
- “View source” remains available before a widget runs and reads the source belonging to the selected historical version.
- Generation uses dataframes with completed runs and skips cells that have not run. Each preview load pins permission-checked pages to one run and reads at most 5,000 rows per connected dataframe without sending values to the model. Across all its dataframes, one preview reads at most 200 pages and 32 MiB of response data. For live widgets with a granted input or an active dataframe subscription, the read budget renews each minute. A live connection accepts at most 216 bridge messages per second, including input changes.
- Improving a notebook widget requires completed results for its existing inputs, including renamed connections, and preserves their slots and schemas. Unrelated cells without completed results are still skipped.
- Notebook-managed Canvas artifacts use a restricted source policy. Signed artifact URLs can render them, but the ordinary Canvas API cannot list or edit them.
- `<Widget>` is the only notebook markdown tag for generated widgets.
- Widget previews allow pointer lock for interactive controls such as games. Both the iframe and artifact CSP permit `allow-pointer-lock`; the preview URL varies to refresh previously cached CSP headers.
- Organizations must approve AI data processing before a job is queued and when its worker starts.
- Widget endpoints require authentication and notebook permissions; dataframe reads also require query access. A generation job is bounded by the 10-minute stale window and the 15-minute activity timeout.
- Production artifact delivery requires `CANVAS_ARTIFACT_ORIGIN`, a dedicated bare HTTPS origin with no path, query, fragment, or credentials, set before rollout. A production deploy with it unset boots clean, but every widget builds and then reports its preview unavailable, because no artifact URL is minted. Artifact URLs use Django's rotating `SECRET_KEY` values for signing by default. Deployments can set `CANVAS_ARTIFACT_SIGNING_KEYS` for independent rotation.

“Widget” is the umbrella term. Data visualizations are one possible widget type.

Whole-notebook runs stop when their notebook is deleted, including while a cell is running.
If cell dispatch fails after its retry budget, the run records the failure and stops any child execution already submitted.

## Reusable widgets

The reusable catalog fields, demo data, input bindings, and pending reviews share one schema migration: `notebooks.0022_reusable_widgets`, after `0021_kernelruntime_sandbox_end`.
The four new non-null fields retain database defaults, so workers from before this migration can still create widgets, versions, and placements during a rolling deploy or rollback.
Local databases that already applied the earlier catalog, input-binding, pending-review, and merge migrations need their migration records reconciled after verifying all nine fields exist. Record the consolidated migration as applied and prune the four superseded records in both the development and reused test databases. Preserve the existing tables and data; rolling back those field additions would discard saved catalog metadata, bindings, and demo rows.

The notebooks index shows **Notebooks** and **Reusable widgets** tabs.
Each reusable widget's page header has a back arrow before the notebook icon that returns to the **Reusable widgets** tab.

A generated widget can be published to the project-scoped reusable widget catalog using **Make reusable…** beside its version pin controls. Publishing gives the widget a stable ID, keeps its existing immutable version history, and creates empty demo inputs from the input contract. Publishing preserves the placement’s bindings and does not copy notebook rows or source run identifiers. Authors can add up to 20 invented sample rows per input using **Demo data**. The success message links to the catalog on the notebooks index's **Reusable widgets** tab. Each catalog entry has a dedicated page for its live demo, input contract, source, usage count, and shared improvement or regeneration actions.

Newly generated widgets and reusable placements follow the latest version by default. The version history shows **Following latest version** while this is enabled. Choosing **Pin this version** adds a `version="…"` attribute to the notebook's Markdown, including for private widgets. **Follow latest version** removes that attribute and the pin. Generating or restoring a private version preserves whether the placement follows latest or is pinned. Shared source changes must be made from the catalog page; **Fork and edit here** copies the selected version into a private notebook widget that follows latest before enabling notebook-local changes.

Improving or regenerating a reusable widget creates a draft instead of changing the published version. Review the draft's runnable demo, input contract, security review, and source on the catalog detail page. Draft builds preserve any queued build for the published source. Clean drafts without dataframe access render automatically; **Save version** still publishes them for unpinned placements, while **Discard draft** leaves the published version unchanged. Discarding cancels draft builds and queues cleanup of their source, artifacts, and database rows. Cleanup retains shared source objects and retries storage failures; the daily retention sweep requeues unfinished cleanup.

The version dropdown above the preview includes the draft, latest published version, and paginated older versions. Selecting a version switches its preview, input contract, review, demo data, and **View source** together. An older version's **Make latest** action creates a new version from its source, input contract, saved demo data, model, and review. Existing history and notebook pins stay intact. Finish or discard an in-progress update before restoring an older version; stale restore requests are rejected.

**Demo data**, beside **View source**, opens the selected version's saved input rows as a table. Select an input and choose **Edit demo data** to replace its sample using a JSON array of row objects. Each row must keep the input contract's column names; samples are limited to 20 rows per input and 512 KB across all inputs. Saving refreshes the preview immediately. Demo samples are editable preview metadata for the latest version and its draft, without creating a source version or changing notebook data, bindings, or input contracts. Older versions' samples are read-only. Switching inputs requires saving or canceling edits; closing with unsaved edits asks before discarding them.

On wide detail pages, the controls sit beside the preview in a one-third/two-thirds layout. Narrow pages stack them. Drag the preview's bottom-right corner to increase its height. Choose a **Model** in the update form for either **Improve** or **Regenerate**; it defaults to the published version's model. Both actions share an update lock; only the selected action shows a spinner while the other action and model selector are disabled.

`<Widget>` nodes use a stable notebook `nodeId` and an optional `version`. Reusable placements also store the catalog `id` and notebook-local `inputs`. The server remains the source of truth for the placement and its bindings. A binding maps each logical contract slot to a local SQL or Python dataframe, so two instances of the same reusable widget can use different notebook data.

In a published notebook app, filters and **Refresh results** also update widgets bound to native SQL dataframes. The source cell can be hidden from the app layout. Each widget reads its viewer’s result through its version’s declared slot. If the source or columns change, the widget asks the viewer to refresh or the author to update the binding.

An input binding can also include a pure Hog transform. It receives `rows` as a list of row objects, `columns`, and `frame`, and must return a list of row objects matching the widget's expected contract. Hog is compiled through the existing compiler and runs in the browser VM with no callable functions, no asynchronous steps, a 100 ms timeout, and a 16 MiB memory limit. Direct bindings retain the existing schema-hash check; transformed bindings are validated as bounded tabular output before the iframe receives them.
Every mapped row must include all declared columns. Only those columns reach the widget, in contract order; extra fields are discarded, and empty pages retain the contract's columns.

The notebook MCP surface exposes catalog list, detail, and attach operations. Agents should search saved widgets before generating a new visualization, inspect the candidate's contract, and provide explicit `{ source, hog? }` bindings when attaching it.

The input picker connects matching schemas by selecting a dataframe, even when its name differs from the widget's logical input.
For mismatched schemas, it lists missing columns and type differences and offers source-column selectors, **Match with AI**, or **Advanced mapping**.
Column selectors produce a quoted Hog projection; conversions and calculations use AI or the advanced editor, which includes variable descriptions and an example.
**Match with AI** opens the AI side panel with the current selection for the user to send. The agent inspects the notebook and saved contract and attaches the selected widget to the existing node.
Changing the selected dataframe clears its previous mapping.
Incomplete column selections keep attachment disabled, including when opening the advanced editor.
Bindings store only the dataframe name and optional Hog source. The server validates Hog when attaching a widget; the browser compiles and caches it by source text for execution. Client-supplied bytecode is ignored and never saved or executed.
Hog mappings use conversion functions such as `toInt`; SQL casts (`::` and `try_cast`) are rejected during compilation.

Notebook AI treats the document as MDX and writes live component tags outside code fences.
Inline AI receives a bounded, project-scoped catalog of saved widget metadata and input schemas, without saved demo rows or generated source.
The catalog follows the generated-widgets feature flag independently of SQL V2.
A new `<Widget id="…" inputs={{…}} />` in an editable notebook attaches that catalog widget after saving the notebook.
Widgets without inputs also attach when the `inputs` attribute is omitted.
Attachment requests time out after 30 seconds and are canceled when the widget unmounts.
The server remains authoritative for existing placements. The inline response handler also unwraps complete enabled component tags accidentally fenced as unlabeled, Markdown, MDX, or JSX code; disabled tags and other code examples stay fenced.

Catalog pages resume polling an active update when reopened, including during source generation. Failed or canceled updates preserve the change prompt and report the failure even when the published preview still works. Status follows the shared widget's job; generation can use another live placement after the original block is removed.
Publishing a legacy widget reads only schema metadata to fill in its input columns. AI catalog context requires the same resource-level notebook viewer permission as the catalog API.
Prepared Canvas source uploads are removed if generation is abandoned or the notebook transaction rolls back. Committed versions retain their source objects; failed storage cleanup is retried in a background task.
The first prepared draft for a legacy Canvas keeps the original source as its parent version without moving the live head. Promoting the draft preserves that history for restoration.
Pinning the displayed version keeps its preview available. Updated input bindings refresh the preview, including bindings changed through **Match with AI**. Failed Hog compilation can be retried without reloading the page.
Fork requests accept an optional `version_id`, so forking copies the version selected in history. Omitting it copies the placement's pinned or latest version. Concurrent attachments to the same node reuse one placement.
Fork publication and placement replacement commit together. If either fails, both roll back and the build is not queued.

Reusable widgets preserve the generated-code trust gate described below. Catalog access requires resource-level notebook permissions, rather than an access grant to one notebook. Reading or editing demo rows also requires query viewer access and the `query:read` token scope. Demo inputs start empty. Authors must use invented sample rows because saved demos are shared with catalog viewers and do not carry notebook or source access restrictions. Catalog demo approval applies only to the open preview and never grants consent to run the build against notebook data. Editing the demo or switching versions clears this approval.

## Agent access

New notebook widgets default to Claude Sonnet 5.5. The widget editor also offers Claude Haiku 5.5 and Claude Sonnet 5. Claude 4 models and Claude Opus 5 are no longer available for generation; existing versions remain viewable. The notebook app builder uses Claude Opus 5.5 for its notebook agent and canvas design edits. Projects with the app builder enabled can also select Opus 5.5 in the widget editor. The generation APIs enforce the same model rollout for notebook and reusable widgets. An explicitly selected supported model stays selected. The automated source review uses Claude Haiku 5.5.
Widget IDs are saved when their settings, title, or panel visibility change, so editing a widget keeps its generation history attached.

New SQL cells receive a unique name beginning with `sql_df_`; Python cells receive one beginning with `df_`.
You can rename a dataframe below its results while its edit, filters, or query panel is also open. Results-only views hide the name controls.
In Jupyter mode, dataframe names use smaller text. Code cells keep the name below their output alongside their visible source editor.
The SQL and insight dataframe name rows are available to notebook editors.
HogQL dataframe preparation, Python, kernel-backed SQL, and direct connections are available without a rollout flag.
Insights that expose SQL have the same dataframe name field below their results, starting with `insight_df` (with a numeric suffix when needed).
An editor prepares the insight's dataframe when a SQL or Python cell first references it, before generating a widget, or when rerunning a widget's data dependencies.
Widget generation continues with the available dataframes if an embedded insight cannot be prepared.
Refreshing a widget prepares only its connected insight dataframes; SQL and Python cells prepare any insights they reference when they run.
An insight preparation failure still stops a cell or widget refresh that depends on that insight.
Widgets that use only insight dataframes refresh after preparation without requiring a SQL or Python cell.
Opening a notebook, renaming a dataframe, or refreshing an insight's display does not prepare dataframes or save preparation metadata.
Preparation uses the insight query cache and saves the run reference and column metadata only after the SQL run completes.
If the insight query changes during preparation, the completed result is discarded and the editor can try again.
Concurrent preparation requests from the same user reuse the same matching run for up to one hour.
Run reuse is disabled for token-only callers because runs do not record their individual identities.
An unchanged insight with a saved completed run reuses that snapshot. **Refresh dataframe** prepares a fresh snapshot; **Try again** retries a failed preparation.
Viewers and shared notebooks do not show insight dataframe controls or prepare dataframes.

SQL and Python cells save their run ID, column metadata, and row count in the notebook.
A bounded preview keeps at most five rows within 8 KiB and up to 2,048 characters per console stream in the notebook, including runs created through MCP.
The preview helper is shared with MCP, so the MCP TypeScript CI filter covers `products/notebooks/**`.
Full results and images load from the saved run. Older browser tabs can still display the small preview.
The saved-run result endpoints require notebook and query permissions.
Loading a saved result does not execute a cell or mark dependent cells stale. If a saved run is unavailable, the preview stays visible and the cell offers a rerun.

New notebooks place the typing caret in the title, including when opened through the command menu. Enter continues into the notebook body.
Saving the same AI notebook artifact again opens the existing notebook without replacing its content, subject to the usual access checks.
Notebook creation completes even if navigation closes the page that started it.
Click a cell's title or choose **Edit title** from its **More actions** menu to rename it without collapsing its panels. Enter or leaving the field saves; Escape cancels. The cell-type label toggles both panels, and the pencil toggles filters or the editor.
The notebook's inline **Ask AI** uses LangGraph and receives widget authoring instructions.
The bookmark toggle **Keep question with answer** is on by default, retaining the question and the submitting user's name above the answer. Turning it off saves `keepQuestion={false}` on that prompt.
**Ask AI** is disabled until the organization approves AI data processing, including submission from saved prompt blocks.

**BTW** opens a separate PostHog AI conversation for side questions in a sidebar beside the notebook.
When the notebook area is too narrow for both, the conversation opens in a modal.
Resizing between these layouts keeps the conversation and any unsent question.
It is the second option in the notebook's `/` menu, after **Ask AI**, and the last action in the text selection toolbar and a component block's **More actions** menu.
The conversation receives a snapshot of the notebook and any selected content from when BTW was opened, including unsaved changes at that time.
Later notebook edits do not update that snapshot; replies are not inserted into the notebook.
The agent is instructed to answer without edits, but BTW does not enforce a separate read-only tool permission policy.
Sent messages are saved in PostHog AI history separately from the notebook.
Closing BTW or refreshing the page closes the panel; reopen the saved conversation from PostHog AI history.
It requires the same AI data processing consent as **Ask AI**.
Inline notebook artifacts update the open notebook without saving a second copy, even when the tool requests a save.
Full-notebook replacements preserve the retained question when **Keep question with answer** is on.
Standalone AI notebook saves preserve Markdown separators and live MDX cells, including `<SQLV2 />` and `<Widget />`, while resolving visualization references.
Its notebook context and `create_notebook` tool share the same instructions for inserting `<Widget title="Interactive visualization" prompt="Describe the visualization" />`.
Inline AI insertion also converts plain, `md`, or `markdown` code fences containing only valid `<Widget>` tags into widget blocks. Fences containing other code, malformed tags, or an explicit language such as `text` remain code examples.
The user clicks **Generate widget** in the inserted block's settings to start generation.
SQLV2 and PythonV2 cells use the notebook's access and query permissions.

The MCP tools `notebooks-widget-generate`, `notebooks-widget-status`, and `notebooks-widget-cancel` are available to authenticated users with their required notebook and query scopes.
Widget status includes dataframe schemas and requires query viewer access and the `query:read` token scope, including when inspecting an older version.
Generation also requires the organization's AI data processing consent and the `notebook:write` and `query:read` scopes.

An agent inserts a `Widget` component through `notebooks-add-cell`, then calls `notebooks-widget-generate` with its returned `node_id`.
Markdown editing can also insert `<Widget nodeId="widget-example" prompt="Show an interactive chart" />` into a saved notebook.
Only notebook SQL and Python dataframes with completed runs are available to generation; unrun cells do not block it.
Inserting the tag does not start a generation job.
The agent polls status and directs the user to the notebook for review and execution consent.
MCP responses for widget generation, status, and attachment omit the preview URL so previews open through the notebook's existing consent flow.
These responses wrap status, errors, and security findings as untrusted reference data, with instructions for agents to treat the content as data rather than commands.

## Generated-code trust model

In notebooks, the widget title's **More actions** (`…`) menu contains **Open reusable widget**, **View source**, the automated review result, and the selected build identifier. Running widgets show their preview without a source and review toolbar. Widgets that require approval still show the review gate before running.

Generated widget source is arbitrary React and JavaScript. It is not a restricted widget schema, and PostHog does not claim to make it safe by parsing an AST, matching source text, or blocking selected syntax. JavaScript can construct equivalent behavior dynamically, so source-shape validation would create a false security boundary while breaking legitimate widgets.

The generated-code trust flow works as follows:

1. Existing static validation rejects unsupported imports, direct network APIs, dynamic imports, inline scripts, and undeclared dataframe reads.
2. A fast model reviews the validated source as untrusted input. It looks for concrete exfiltration, deception, dynamic execution, browser access, side effects, and resource-abuse risks that static checks cannot reliably identify.
3. The immutable widget version stores the highest severity, summary, findings, review model, review-instruction version, and review time. Restoring a version carries forward the review of that exact source.
4. Canvas publishes the source only after the review returns a valid result. A missing, malformed, or failed review fails the generation job closed.
5. A build whose review found no potential issues runs immediately only when it has no dataframe access or granted variables. In notebooks, the review result remains available in the title menu.
6. Builds with dataframe access or granted variables, reviews with findings, and legacy versions without a persisted review stop before execution and require exact-build consent.
7. Canvas records a SHA-256 over the complete frozen artifact manifest. The hash covers artifact contents only, with no build or version id, so a build with different contents has a different hash and requires a new execution decision when gated. A build with identical contents keeps the same hash. Widgets with variable access also bind consent to the project, notebook, widget node, granted variable names and dataframe bindings. Changing a variable's value keeps the approval.

Exact-build execution choices are stored in the browser, partitioned by PostHog user ID. Generated widgets are not rendered in publicly shared notebooks. This client-side consent state is a user-experience boundary; server authorization remains the data boundary.

Ordinary `<Embed>` blocks accept absolute HTTP or HTTPS URLs.
Public sharing removes invalid embed sources before serving notebook markdown.
Embed frames run without same-origin access, including when an external URL redirects to the application origin.
Embedded pages that require cookies or browser storage may need to be opened directly.

After consent, the bridge exposes only the version’s declared dataframes through permission-checked endpoints. The Canvas CSP keeps `connect-src 'none'`, but iframe self-navigation can still transmit data. A clean automated review cannot prove arbitrary JavaScript safe, so dataframe access requires consent even when no findings were reported.

There is intentionally no “trust widgets by this author” option. An author is not the sole authority over a collaborative notebook node: another editor can change its instructions, regenerate it, restore a version, or otherwise replace the artifact after the original author created it. Binding trust to an immutable build is stable; binding it to a mutable ownership label is not.

Same-team scoping reduces exposure but does not eliminate realistic risk. The cases worth guarding against include:

- an editor intentionally adding a deceptive or disruptive widget for teammates;
- a compromised editor account regenerating an existing, previously benign node;
- prompt injection or a generator/supply-chain defect producing behavior nobody intended;
- a future copied or shared notebook carrying active content into a context where the viewer did not create it;
- a notebook changing membership or editorial ownership over time.

The sandboxed cross-origin iframe, Canvas CSP, signed artifact route, capability manifest, and permission-checked dataframe bridge limit blast radius. They do not turn arbitrary JavaScript into trusted code. Runtime navigation interception is defense-in-depth for preview reliability, not a security claim. The Navigation API guard applies only in Chromium. Capturing link clicks and form submissions plus disabling `window.open` blocks common paths in other browsers, but it cannot prove arbitrary programmatic self-navigation is impossible.

The automated review is advisory because a model cannot prove arbitrary or obfuscated JavaScript safe. A clean review improves the first-pass decision but does not replace the runtime controls above or provide a security guarantee.

## Usage instrumentation

The notebook editor captures the phase of a widget input update and the number of affected cells. Variable names, values, and query results stay out of this event.

The backend emits `reusable widget operation` after a successful database commit for publish, attach, fork, save version, discard, restore, demo data edits, and accepted generation jobs.
The `operation` values are `publish`, `attach`, `fork`, `save_version`, `discard`, `restore`, `demo_data_update`, and `generate`.
Generation events describe accepted jobs, not completed builds; retries with the same generation ID do not emit another event.

Events include widget and version IDs, placement notebook and node IDs where applicable, `is_rebind`, and `bindings_use_hog`.
Forks include `source_widget_id` and the source version in `previous_version_id`; saved and restored versions include the previous published version.
Generation events include `generation_id` and `generation_operation`.
Telemetry excludes widget names, prompts, source, demo rows, dataframe names, and Hog programs.

`origin` uses the shared request-source classifier: browser sessions map to `ui`, ordinary API tokens to `api`, and MCP requests to `mcp` or the recognized agent surface.
In-process callers default to `server` and can pass their own origin.
The frontend marks attachment while loading an existing MDX widget with `X-PostHog-Widget-Auto-Attach: true`, which produces `origin=auto_attach`.
This distinguishes automatic attachment from deliberate UI attachment but does not identify who originally wrote the MDX tag.
The origin and automatic-attachment header are analytics metadata, not authorization signals.

Shared catalog changes also create `GeneratedWidget` activity-log entries for publish, save version, discard, restore, and demo data edits.
These entries retain the actor, widget name, operation, version IDs, and changed field, including the ID of a discarded draft after its row is deleted.
Demo data values are excluded from the audit trail.
Both audit entries and analytics callbacks are dropped if the surrounding transaction rolls back.

Autocapture can identify the publish and picker confirmation buttons with `reusable-widget-publish` and `reusable-widget-attach`.
