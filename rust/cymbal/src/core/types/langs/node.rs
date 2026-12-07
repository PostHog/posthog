use crate::{
    error::{FrameError, JsResolveErr, ResolveError, UnhandledError},
    frames::{record_frame_resolution_failure, Context, ContextLine, Frame},
    langs::CommonFrameMetadata,
    metric_consts::{MAPPED_FRAME_CONTEXT, SOURCEMAP_IGNORED_FRAME},
    sanitize_string,
    symbolication::symbol_store::{
        chunk_id::OrChunkId, sourcemap::OwnedSourceMapCache, SymbolCatalog,
    },
};
use common_types::error_tracking::FrameId;
use reqwest::Url;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha512};
use symbolic::sourcemapcache::{File, ScopeLookupResult, SourceLocation, SourcePosition};
use tracing::warn;

use super::{
    js::FrameLocation,
    utils::{add_raw_to_junk, get_sourcelocation_context},
};

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct RawNodeFrame {
    pub filename: String,    // The relative path of the file the context line is in
    pub function: String,    // The name of the function the exception came from
    pub lineno: Option<u32>, // The line number of the context line
    pub colno: Option<u32>,  // The column number of the context line
    pub module: Option<String>, // The python-import style module name the function is in. TODO - this seems like a copy-paste error?
    pub context_line: Option<String>, // The line of code the exception came from
    #[serde(default)]
    pub pre_context: Vec<String>, // The lines of code before the context line
    #[serde(default)]
    pub post_context: Vec<String>, // The lines of code after the context line
    #[serde(alias = "chunkId", skip_serializing_if = "Option::is_none")]
    pub chunk_id: Option<String>,
    // Set instead of `chunk_id` when the runtime already applied this chunk's source map, as Bun
    // does for a compiled executable. The position is then in original source, so the chunk only
    // supplies the source context.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mapped_chunk_id: Option<String>,
    #[serde(flatten)]
    meta: CommonFrameMetadata,
}

impl RawNodeFrame {
    pub async fn resolve_frame<C>(
        &self,
        team_id: i32,
        catalog: &C,
        context_lines: usize,
    ) -> Result<Frame, UnhandledError>
    where
        C: SymbolCatalog<OrChunkId<Url>, OwnedSourceMapCache>,
    {
        let Some(chunk_id) = &self.chunk_id else {
            return match &self.mapped_chunk_id {
                Some(mapped_chunk_id) => {
                    self.add_mapped_source_context(team_id, catalog, mapped_chunk_id, context_lines)
                        .await
                }
                None => Ok(self.into()),
            };
        };

        match self
            .resolve_impl(team_id, catalog, chunk_id.clone(), context_lines)
            .await
        {
            Ok(frame) => Ok(frame),
            Err(ResolveError::ResolutionError(FrameError::JavaScript(e))) => Ok((self, e).into()),
            Err(ResolveError::ResolutionError(FrameError::MissingChunkIdData(chunk_id))) => {
                Ok((self, JsResolveErr::NoSourcemapUploaded(chunk_id)).into())
            }
            Err(ResolveError::ResolutionError(e)) => {
                warn!(
                    team_id,
                    "Unexpected Node.js symbol resolution error: {:?}", e
                );
                Ok((self, JsResolveErr::InvalidSourceMap(e.to_string())).into())
            }
            Err(ResolveError::UnhandledError(e)) => Err(e),
        }
    }

    async fn resolve_impl<C>(
        &self,
        team_id: i32,
        catalog: &C,
        chunk_id: String,
        context_lines: usize,
    ) -> Result<Frame, ResolveError>
    where
        C: SymbolCatalog<OrChunkId<Url>, OwnedSourceMapCache>,
    {
        if let Some(location) = self.get_location() {
            // We need a chunk ID to resolve a frame
            let chunk_ref = OrChunkId::ChunkId(chunk_id);
            let sourcemap = catalog.lookup(team_id, chunk_ref).await?;
            let smc = sourcemap.get_smc();
            // JS stack frame lines and columns are 1-based, but the sourcemap cache is 0-based
            let generated_position = SourcePosition::new(
                location.line.saturating_sub(1),
                location.column.saturating_sub(1),
            );
            if let Some(location) = smc.lookup(generated_position) {
                let mut frame = Frame::from((self, location, context_lines));
                if sourcemap.is_source_ignored(generated_position) {
                    frame.in_app = false;
                    metrics::counter!(SOURCEMAP_IGNORED_FRAME, "runtime" => "node").increment(1);
                }
                Ok(frame)
            } else {
                Err(JsResolveErr::TokenNotFound(
                    self.function.clone(),
                    location.line,
                    location.column,
                )
                .into())
            }
        } else {
            Ok(self.into())
        }
    }

    async fn add_mapped_source_context<C>(
        &self,
        team_id: i32,
        catalog: &C,
        mapped_chunk_id: &str,
        context_lines: usize,
    ) -> Result<Frame, UnhandledError>
    where
        C: SymbolCatalog<OrChunkId<Url>, OwnedSourceMapCache>,
    {
        let mut frame = Frame::from(self);
        frame.column = self.colno;
        add_raw_to_junk(&mut frame, self);

        let chunk_ref = OrChunkId::ChunkId(mapped_chunk_id.to_string());
        let sourcemap = match catalog.lookup(team_id, chunk_ref).await {
            Ok(sourcemap) => sourcemap,
            // The frame keeps its position and name, but stays unresolved, so it is cached for the
            // short unresolved TTL and picks up its source context once the map is uploaded.
            Err(ResolveError::ResolutionError(error)) => {
                metrics::counter!(MAPPED_FRAME_CONTEXT, "outcome" => "no_symbol_set").increment(1);
                let reason = match error {
                    FrameError::MissingChunkIdData(chunk_id) => {
                        JsResolveErr::NoSourcemapUploaded(chunk_id)
                    }
                    FrameError::JavaScript(error) => error,
                    error => JsResolveErr::InvalidSourceMap(error.to_string()),
                };
                record_frame_resolution_failure("javascript", reason.metric_reason(), &reason);
                frame.resolved = false;
                frame.resolve_failure = Some(reason.to_string());
                return Ok(frame);
            }
            Err(ResolveError::UnhandledError(e)) => return Err(e),
        };

        let smc = sourcemap.get_smc();
        let context = self.lineno.and_then(|lineno| {
            let filename = source_path_key(&self.filename);
            let file = smc.files().find(|file| {
                file.name()
                    .is_some_and(|name| source_path_key(name) == filename)
            })?;
            file_context(&file, lineno.saturating_sub(1) as usize, context_lines)
        });

        let outcome = if context.is_some() {
            "added"
        } else {
            "no_source"
        };
        metrics::counter!(MAPPED_FRAME_CONTEXT, "outcome" => outcome).increment(1);
        if context.is_some() {
            frame.context = context;
        }
        Ok(frame)
    }

    pub fn get_location(&self) -> Option<FrameLocation> {
        if let (Some(lineno), Some(colno)) = (self.lineno, self.colno) {
            Some(FrameLocation {
                line: lineno,
                column: colno,
            })
        } else {
            None
        }
    }

    pub fn frame_id(&self) -> String {
        if let Some(mapped_chunk_id) = &self.mapped_chunk_id {
            return self.mapped_frame_id(mapped_chunk_id);
        }
        let mut hasher = Sha512::new();
        self.context_line
            .as_ref()
            .inspect(|c| hasher.update(c.as_bytes()));
        hasher.update(self.filename.as_bytes());
        hasher.update(self.function.as_bytes());
        hasher.update(self.lineno.unwrap_or_default().to_be_bytes());
        // In a minified bundle every frame shares the file, the line (1), an anonymized
        // function name, and the context line — the column is the only discriminator, so
        // leaving it out of the id collapses distinct frames into one cached resolution.
        hasher.update(self.colno.unwrap_or_default().to_be_bytes());
        self.module
            .as_ref()
            .inspect(|m| hasher.update(m.as_bytes()));
        self.pre_context
            .iter()
            .chain(self.post_context.iter())
            .for_each(|line| {
                hasher.update(line.as_bytes());
            });
        format!("{:x}", hasher.finalize())
    }

    // The fields above run together, so a crafted frame without a mapped chunk id could hash the same
    // bytes as a mapped one, for example with the chunk id as a last line of post_context. Here each
    // field carries its length and whether it is present, between a 0xFF byte at each end. 0xFF is
    // never valid UTF-8, so the input above can hold it only in the 8 bytes of lineno and colno,
    // never at two places more than 8 bytes apart.
    fn mapped_frame_id(&self, mapped_chunk_id: &str) -> String {
        fn text(hasher: &mut Sha512, value: &str) {
            hasher.update((value.len() as u64).to_be_bytes());
            hasher.update(value.as_bytes());
        }
        fn optional_text(hasher: &mut Sha512, value: Option<&str>) {
            hasher.update([u8::from(value.is_some())]);
            value.inspect(|value| text(hasher, value));
        }
        fn optional_number(hasher: &mut Sha512, value: Option<u32>) {
            hasher.update([u8::from(value.is_some())]);
            value.inspect(|value| hasher.update(value.to_be_bytes()));
        }
        fn lines(hasher: &mut Sha512, lines: &[String]) {
            hasher.update((lines.len() as u64).to_be_bytes());
            lines.iter().for_each(|line| text(hasher, line));
        }

        let mut hasher = Sha512::new();
        hasher.update([0xFF_u8]);
        text(&mut hasher, "mapped node frame v1");
        text(&mut hasher, mapped_chunk_id);
        // A frame that also has a chunk id resolves through that, so it must not share the id.
        optional_text(&mut hasher, self.chunk_id.as_deref());
        optional_text(&mut hasher, self.context_line.as_deref());
        text(&mut hasher, &self.filename);
        text(&mut hasher, &self.function);
        optional_number(&mut hasher, self.lineno);
        optional_number(&mut hasher, self.colno);
        optional_text(&mut hasher, self.module.as_deref());
        lines(&mut hasher, &self.pre_context);
        lines(&mut hasher, &self.post_context);
        // The cache keeps a resolved frame's in_app, which the sender sets, so a frame with the other
        // value must not reuse it.
        hasher.update([u8::from(self.in_app())]);
        hasher.update([0xFF_u8]);
        format!("{:x}", hasher.finalize())
    }

    // Clients compute in_app from their local layout (and default to true when
    // unsure), so identical stacks arrive with different in_app masks depending
    // on the host they were captured on. Fingerprinting selects frames by in_app,
    // so each mask would mint a new fingerprint for the same crash. Demote frames
    // that are clearly dependency or runtime code; we never promote, so an explicit
    // client in_app=false still wins. Mirrors the node_modules check already applied
    // on the sourcemap-resolved path, extending it to the unresolved frame paths.
    pub fn in_app(&self) -> bool {
        self.meta.in_app && !is_dependency_source(&self.filename)
    }

    pub fn get_context(&self) -> Option<Context> {
        let context_line = self.context_line.as_ref()?;
        let lineno = self.lineno?;

        let line = ContextLine::new(lineno, context_line);

        let before = self
            .pre_context
            .iter()
            .rev()
            .enumerate()
            .map(|(i, line)| ContextLine::new_rel(lineno, -(i as i32) - 1, line.clone()))
            .collect();
        let after = self
            .post_context
            .iter()
            .enumerate()
            .map(|(i, line)| ContextLine::new_rel(lineno, (i as i32) + 1, line.clone()))
            .collect();
        Some(Context {
            before,
            line,
            after,
        })
    }
}

impl From<&RawNodeFrame> for Frame {
    fn from(raw: &RawNodeFrame) -> Self {
        Frame {
            frame_id: FrameId::placeholder(),
            mangled_name: raw.function.clone(),
            line: raw.lineno,
            column: None,
            source: Some(raw.filename.clone()),
            in_app: raw.in_app(),
            resolved_name: Some(raw.function.clone()),
            lang: "javascript".to_string(),
            resolved: true,
            resolve_failure: None,

            junk_drawer: None,
            context: raw.get_context(),
            synthetic: raw.meta.synthetic,
            suspicious: false,
            module: raw.module.clone(),
            code_variables: None,
        }
    }
}

impl From<(&RawNodeFrame, SourceLocation<'_>, usize)> for Frame {
    fn from((raw_frame, location, context_lines): (&RawNodeFrame, SourceLocation, usize)) -> Self {
        let resolved_name = match location.scope() {
            ScopeLookupResult::NamedScope(name) => Some(sanitize_string(name.to_string())),
            ScopeLookupResult::AnonymousScope => Some("<anonymous>".to_string()),
            ScopeLookupResult::Unknown => None,
        };

        let source = location
            .file()
            .and_then(|f| f.name())
            .map(|s| s.to_string());

        // Demote-only, consistent with the unresolved paths: honor an explicit
        // client in_app=false rather than promoting it back to true on resolution.
        // Base on raw_frame.in_app() so the raw filename is still checked when the
        // resolved source has no name.
        let in_app = raw_frame.in_app() && !source.as_deref().is_some_and(is_dependency_source);

        let mut res = Self {
            frame_id: FrameId::placeholder(),
            mangled_name: raw_frame.function.clone(),
            line: Some(location.line() + 1),
            column: Some(location.column() + 1),
            source: location
                .file()
                .and_then(|f| f.name())
                .map(|s| sanitize_string(s.to_string())),
            in_app,
            resolved_name,
            lang: "javascript".to_string(),
            resolved: true,
            resolve_failure: None,

            junk_drawer: None,
            code_variables: None,
            context: get_sourcelocation_context(&location, context_lines),
            synthetic: raw_frame.meta.synthetic,
            suspicious: false,
            module: raw_frame.module.clone(),
        };

        add_raw_to_junk(&mut res, raw_frame);

        res
    }
}

impl From<(&RawNodeFrame, JsResolveErr)> for Frame {
    fn from((raw_frame, resolve_err): (&RawNodeFrame, JsResolveErr)) -> Self {
        let was_minified = raw_frame
            .get_context()
            .as_ref()
            .map(context_likely_minified)
            .unwrap_or_default();

        let resolved = !was_minified;

        // Only record a frame-resolution-failure when the frame is actually unresolved —
        // when context heuristics say "not minified", the dispatcher emits `FRAME_RESOLVED`
        // and firing here too would double-count.
        if !resolved {
            record_frame_resolution_failure(
                "javascript",
                resolve_err.metric_reason(),
                &resolve_err,
            );
        }

        let resolved_name = if was_minified {
            None
        } else {
            Some(raw_frame.function.clone())
        };

        let resolve_failure = Some(resolve_err.to_string());

        let mut res = Self {
            frame_id: FrameId::placeholder(),
            mangled_name: raw_frame.function.clone(),
            line: raw_frame.lineno,
            column: raw_frame.colno,
            source: None,
            in_app: raw_frame.in_app(),
            resolved_name,
            lang: "javascript".to_string(),
            resolved,
            // Regardless of whather we think this was a minified frame or not, we still put
            // the error message in resolve_failure, so if a user comes along and want to know
            // why we thought a frame wasn't minified, they can see the error message
            resolve_failure,
            junk_drawer: None,
            code_variables: None,
            context: raw_frame.get_context(),
            synthetic: raw_frame.meta.synthetic,
            suspicious: false,
            module: raw_frame.module.clone(),
        };

        add_raw_to_junk(&mut res, raw_frame);

        res
    }
}

fn context_likely_minified(ctx: &Context) -> bool {
    let avg_len = ctx
        .before
        .iter()
        .chain(ctx.after.iter())
        .map(|line| line.line.len())
        .sum::<usize>() as f64
        / (ctx.before.len() + ctx.after.len()) as f64;
    avg_len > 300.0
}

// Source markers that identify non-application Node code: installed dependencies
// (node_modules) and Node's built-in modules (the `node:` scheme, e.g. `node:fs`).
fn is_dependency_source(source: &str) -> bool {
    source.contains("node_modules") || source.starts_with("node:")
}

// Reads only the lines of the context window, through the cache's line index, so a client-sent line
// far down a large file, or past its end, costs no more than one near the top. The window and the
// lines are the ones `get_context_lines` takes from `str::lines`. The index has an empty last line
// after a trailing newline, which `str::lines` doesn't, and every other line holds its newline.
fn file_context(file: &File<'_>, line: usize, context_len: usize) -> Option<Context> {
    let read = |number: usize| {
        let text = file.line(number).filter(|text| !text.is_empty())?;
        let text = text
            .strip_suffix('\n')
            .map_or(text, |text| text.strip_suffix('\r').unwrap_or(text));
        Some(ContextLine::new(number as u32 + 1, text))
    };
    let context_line = read(line)?;
    let start = line.saturating_sub(context_len).saturating_sub(1);
    Some(Context {
        before: (start..line).filter_map(read).collect(),
        line: context_line,
        after: (line + 1..=line.saturating_add(context_len))
            .map_while(read)
            .collect(),
    })
}

fn source_path_key(path: &str) -> String {
    path.replace('\\', "/").trim_start_matches("./").to_string()
}

#[cfg(test)]
mod test {
    use std::sync::Arc;

    use async_trait::async_trait;
    use reqwest::Url;

    use crate::{
        error::{FrameError, ResolveError},
        symbolication::symbol_store::{
            chunk_id::OrChunkId,
            sourcemap::{
                test_support::{source_map_catalog, source_map_catalog_from},
                OwnedSourceMapCache,
            },
            SymbolCatalog,
        },
    };

    use super::RawNodeFrame;

    const BUN_MINIFIED_SOURCE: &str = include_str!("../../../../tests/static/bun/minified.js");
    const BUN_MINIFIED_MAP: &str = include_str!("../../../../tests/static/bun/minified.js.map");
    const BUN_COMPILED_MAP: &str = include_str!("../../../../tests/static/bun/compiled.map");

    struct MissingSourceMapCatalog;

    #[async_trait]
    impl SymbolCatalog<OrChunkId<Url>, OwnedSourceMapCache> for MissingSourceMapCatalog {
        async fn lookup(
            &self,
            _team_id: i32,
            reference: OrChunkId<Url>,
        ) -> Result<Arc<OwnedSourceMapCache>, ResolveError> {
            Err(FrameError::MissingChunkIdData(reference.to_string()).into())
        }
    }

    fn mapped_frame(filename: &str) -> RawNodeFrame {
        serde_json::from_value(serde_json::json!({
            "filename": filename,
            "function": "buildGreeting",
            "lineno": 9,
            "colno": 19,
            "context_line": "throw new Error('A greeting needs a name')",
            "mapped_chunk_id": "A691190886B5686064756E2164756E21",
        }))
        .unwrap()
    }

    #[tokio::test]
    async fn bun_minified_frames_resolve_to_their_original_names() {
        let catalog = source_map_catalog_from(BUN_MINIFIED_SOURCE, BUN_MINIFIED_MAP);

        for (function, column, source, line, name) in [
            ("e", 34, "../src/lib/greeting.ts", 9, "buildGreeting"),
            ("o", 127, "../src/index.ts", 4, "main"),
        ] {
            let raw: RawNodeFrame = serde_json::from_value(serde_json::json!({
                "filename": "dist/index.js",
                "function": function,
                "lineno": 2,
                "colno": column,
                "chunk_id": "03B517FF0A4236B764756E2164756E21",
            }))
            .unwrap();

            let frame = raw.resolve_frame(1, &catalog, 0).await.unwrap();
            assert_eq!(frame.source.as_deref(), Some(source), "{function}");
            assert_eq!(frame.line, Some(line), "{function}");
            assert_eq!(frame.resolved_name.as_deref(), Some(name), "{function}");
        }
    }

    #[tokio::test]
    async fn mapped_frames_take_source_context_from_the_upload_and_keep_their_position() {
        let catalog = source_map_catalog_from(
            "//# debugId=A691190886B5686064756E2164756E21",
            BUN_COMPILED_MAP,
        );

        for filename in [
            "src/lib/greeting.ts",
            "./src/lib/greeting.ts",
            "src\\lib\\greeting.ts",
        ] {
            let frame = mapped_frame(filename)
                .resolve_frame(1, &catalog, 5)
                .await
                .unwrap();

            assert_eq!(
                (frame.line, frame.column),
                (Some(9), Some(19)),
                "{filename}"
            );
            assert_eq!(frame.source.as_deref(), Some(filename), "{filename}");
            assert_eq!(
                frame.resolved_name.as_deref(),
                Some("buildGreeting"),
                "{filename}"
            );
            let context = frame.context.expect(filename);
            assert_eq!(context.line.number, 9, "{filename}");
            assert!(
                [&context.line]
                    .into_iter()
                    .chain(&context.after)
                    .all(|line| !line.line.ends_with('\n')),
                "{filename}"
            );
            assert_eq!(
                context.after.first().map(|line| line.line.trim()),
                Some("}"),
                "{filename}"
            );
            // greeting.ts has 12 lines and ends with a newline.
            assert_eq!(
                context
                    .after
                    .iter()
                    .map(|line| line.number)
                    .collect::<Vec<_>>(),
                [10, 11, 12],
                "{filename}"
            );
        }
    }

    #[tokio::test]
    async fn mapped_frames_without_an_upload_keep_their_position_and_stay_unresolved() {
        let frame = mapped_frame("src/lib/greeting.ts")
            .resolve_frame(1, &MissingSourceMapCatalog, 1)
            .await
            .unwrap();

        // Unresolved, so the frame cache keeps it only for the short unresolved TTL.
        assert!(!frame.resolved);
        assert!(frame
            .resolve_failure
            .as_deref()
            .is_some_and(|failure| failure.starts_with("No sourcemap uploaded")
                && failure.contains("A691190886B5686064756E2164756E21")));
        assert_eq!(frame.source.as_deref(), Some("src/lib/greeting.ts"));
        assert_eq!((frame.line, frame.column), (Some(9), Some(19)));
        assert_eq!(frame.resolved_name.as_deref(), Some("buildGreeting"));
        assert_eq!(frame.context.unwrap().line.number, 9);
    }

    fn resolvable_frame(column: u32) -> RawNodeFrame {
        serde_json::from_value(serde_json::json!({
            "filename": "bundle.js",
            "function": "minified",
            "lineno": 1,
            "colno": column,
            "chunk_id": "test-chunk",
            "in_app": true,
        }))
        .unwrap()
    }

    #[tokio::test]
    async fn source_map_ignore_list_demotes_only_ignored_sources() {
        let catalog = source_map_catalog();

        let vendor = resolvable_frame(1)
            .resolve_frame(1, &catalog, 0)
            .await
            .unwrap();
        assert!(vendor.resolved);
        assert_eq!(vendor.source.as_deref(), Some("vendor.js"));
        assert!(!vendor.in_app);

        let app = resolvable_frame(11)
            .resolve_frame(1, &catalog, 0)
            .await
            .unwrap();
        assert!(app.resolved);
        assert_eq!(app.source.as_deref(), Some("app.js"));
        assert!(app.in_app);
    }

    #[tokio::test]
    async fn resolves_1_based_frame_positions_to_1_based_source_positions() {
        let catalog = source_map_catalog();

        for (column, expected_source) in [(10, "vendor.js"), (11, "app.js")] {
            let frame = resolvable_frame(column)
                .resolve_frame(1, &catalog, 1)
                .await
                .unwrap();
            assert_eq!(frame.source.as_deref(), Some(expected_source), "{column}");
            assert_eq!((frame.line, frame.column), (Some(1), Some(1)), "{column}");
            assert_eq!(frame.context.as_ref().unwrap().line.number, 1, "{column}");
        }
    }

    #[tokio::test]
    async fn frames_without_a_chunk_id_keep_their_captured_line() {
        let catalog = source_map_catalog();
        let raw: RawNodeFrame = serde_json::from_value(serde_json::json!({
            "filename": "dist/widget.js",
            "function": "renderWidget",
            "lineno": 42,
            "colno": 7,
            "context_line": "renderWidget()",
        }))
        .unwrap();

        let frame = raw.resolve_frame(1, &catalog, 1).await.unwrap();
        assert_eq!(frame.line, Some(42));
        assert_eq!(frame.column, None);
        assert_eq!(frame.source.as_deref(), Some("dist/widget.js"));
        assert_eq!(frame.context.as_ref().unwrap().line.number, 42);
    }

    #[test]
    fn frame_id_distinguishes_columns_on_the_same_line() {
        // Minified bundles put every frame on line 1 of the same file with an anonymized
        // function name and an identical context line, so the column is the only field
        // separating distinct frames. An id that ignores it collapses them into one
        // cached resolution.
        let frame = |colno: u32| -> RawNodeFrame {
            serde_json::from_value(serde_json::json!({
                "filename": "dist/index.js",
                "function": "?",
                "lineno": 1,
                "colno": colno,
                "module": "index",
                "context_line": "!function(){try{var e=global}catch(e){}}();(()=>{\"use strict\"})();",
            }))
            .unwrap()
        };

        assert_ne!(frame(1345).frame_id(), frame(1453).frame_id());
        assert_eq!(frame(1345).frame_id(), frame(1345).frame_id());
    }

    #[test]
    fn frame_id_distinguishes_builds_that_report_the_same_position() {
        let frame = |mapped_chunk_id: &str| -> RawNodeFrame {
            serde_json::from_value(serde_json::json!({
                "filename": "src/index.ts",
                "function": "main",
                "lineno": 4,
                "colno": 17,
                "mapped_chunk_id": mapped_chunk_id,
            }))
            .unwrap()
        };

        assert_ne!(frame("BUILD-A").frame_id(), frame("BUILD-B").frame_id());
    }

    #[test]
    fn frame_id_of_a_mapped_frame_differs_from_crafted_frames() {
        let frame = |chunk_id: Option<&str>,
                     mapped_chunk_id: Option<&str>,
                     post_context: &[&str],
                     in_app: bool| {
            serde_json::from_value::<RawNodeFrame>(serde_json::json!({
                "filename": "src/index.ts",
                "function": "main",
                "lineno": 4,
                "colno": 17,
                "post_context": post_context,
                "chunk_id": chunk_id,
                "mapped_chunk_id": mapped_chunk_id,
                "in_app": in_app,
            }))
            .unwrap()
        };
        let genuine = frame(None, Some("BUILD-A"), &[], true).frame_id();

        for (case, crafted) in [
            (
                "its chunk id moved into post_context",
                frame(None, None, &["BUILD-A"], true),
            ),
            (
                "a chunk id added",
                frame(Some("BOGUS"), Some("BUILD-A"), &[], true),
            ),
            (
                "marked as not in app",
                frame(None, Some("BUILD-A"), &[], false),
            ),
        ] {
            assert_ne!(crafted.frame_id(), genuine, "{case}");
        }
    }

    #[test]
    fn frame_id_of_a_frame_without_a_mapped_chunk_id_stays_the_same() {
        // Stored frames and the frame cache are keyed by this id, so a change would re-resolve every
        // Node frame.
        let frame: RawNodeFrame = serde_json::from_value(serde_json::json!({
            "filename": "src/lib/greeting.ts",
            "function": "buildGreeting",
            "lineno": 9,
            "colno": 19,
            "context_line": "throw new Error('A greeting needs a name')",
            "pre_context": ["function buildGreeting(name) {"],
            "post_context": ["}"],
        }))
        .unwrap();

        assert_eq!(frame.frame_id(), "118168161e775e06e73483ed2def88208e5ca1c3509a9e3b12ae7f5dded1a53808e4eeb4b79e98d268c8d2e4d72c76150a65993acc54a123d8b8f460ab22a956");
    }

    #[test]
    fn test_in_app_normalization() {
        let cases = [
            (
                "node_modules frames are demoted",
                serde_json::json!({
                    "filename": "/app/node_modules/express/lib/router/index.js",
                    "function": "handle",
                    "in_app": true,
                }),
                false,
            ),
            (
                "node builtin modules are demoted",
                serde_json::json!({
                    "filename": "node:internal/process/task_queues",
                    "function": "processTicksAndRejections",
                    "in_app": true,
                }),
                false,
            ),
            (
                "unset in_app defaults true but dependency code is still demoted",
                serde_json::json!({
                    "filename": "/app/node_modules/pg/lib/client.js",
                    "function": "query",
                }),
                false,
            ),
            (
                "application frames stay in_app",
                serde_json::json!({
                    "filename": "/app/src/handlers/user.js",
                    "function": "getUser",
                    "in_app": true,
                }),
                true,
            ),
            (
                "application frame with no in_app field defaults to true",
                serde_json::json!({
                    "filename": "/app/src/index.js",
                    "function": "main",
                }),
                true,
            ),
            (
                "explicit client false is never promoted",
                serde_json::json!({
                    "filename": "/app/src/handlers/user.js",
                    "function": "getUser",
                    "in_app": false,
                }),
                false,
            ),
        ];

        for (case, value, expected) in cases {
            let raw: RawNodeFrame = serde_json::from_value(value).unwrap();
            assert_eq!(raw.in_app(), expected, "{case}");
        }
    }
}
