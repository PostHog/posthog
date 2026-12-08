// Mirrors cli/src/sourcemaps/content.rs, source_pairs.rs and inject.rs; keep byte output identical.
// The rules only hog has are marked where they apply.

use anyhow::{anyhow, Result};
use magic_string::{GenerateDecodedMapOptions, MagicString};
use serde::{
    de::{self, IgnoredAny, MapAccess, Visitor},
    Deserialize, Deserializer, Serialize,
};
use serde_json::Value;
use sourcemap::SourceMap;
use std::{
    collections::BTreeMap,
    fs,
    io::Read,
    path::{Component, Path, PathBuf},
};

use crate::{
    bun,
    constant::{
        CHUNKID_COMMENT_PREFIX, CHUNKID_PLACEHOLDER, CHUNK_ID_NAMESPACE, CODE_SNIPPET_TEMPLATE,
        CODE_SNIPPET_WITH_RELEASE_TEMPLATE, QUOTED_CHUNKID_PLACEHOLDER, RELEASE_ID_PLACEHOLDER,
    },
    node, sources,
};

// A release id longer than this between the snippet halves is not one hog or posthog-cli wrote.
const MAX_RELEASE_ID_LITERAL_BYTES: usize = 256;
pub const SOURCEMAP_REFERENCE_PREFIXES: [&str; 2] =
    ["//# sourceMappingURL=", "//@ sourceMappingURL="];
pub const CHUNK_ID_COMMENT: &str = "//# chunkId=";
pub const DEBUG_ID_COMMENT: &str = "//# debugId=";
// Bun's bundler starts a bundle for its own runtime with this line, plus flags like `@bun-cjs`.
const BUN_PRAGMA: &str = "// @bun";
const MAP_EXTENSION: &str = "map";

fn build_code_snippet(chunk_id: &str, release_id: Option<&str>) -> Result<String> {
    let Some(release_id) = release_id else {
        return substitute_chunk_id(CODE_SNIPPET_TEMPLATE, chunk_id);
    };
    Ok(
        substitute_chunk_id(CODE_SNIPPET_WITH_RELEASE_TEMPLATE, chunk_id)?
            .replace(RELEASE_ID_PLACEHOLDER, &serde_json::to_string(release_id)?),
    )
}

fn substitute_chunk_id(template: &str, chunk_id: &str) -> Result<String> {
    Ok(template.replace(
        QUOTED_CHUNKID_PLACEHOLDER,
        &serde_json::to_string(chunk_id)?,
    ))
}

struct ReleaseSnippetSpan {
    start: usize,
    end: usize,
    release_id_start: usize,
    release_id_end: usize,
}

fn find_release_snippet(source: &str, chunk_id: &str) -> Option<ReleaseSnippetSpan> {
    let (prefix, suffix) = CODE_SNIPPET_WITH_RELEASE_TEMPLATE
        .split_once(RELEASE_ID_PLACEHOLDER)
        .expect("release template has a release id placeholder");
    let suffix = substitute_chunk_id(suffix, chunk_id).ok()?;
    let start = source.find(prefix)?;
    let release_id_start = start + prefix.len();
    let release_id_len = source[release_id_start..].find(&suffix)?;
    if release_id_len > MAX_RELEASE_ID_LITERAL_BYTES {
        return None;
    }
    let release_id_end = release_id_start + release_id_len;
    Some(ReleaseSnippetSpan {
        start,
        end: release_id_end + suffix.len(),
        release_id_start,
        release_id_end,
    })
}

#[derive(Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct SourceMapContent {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub release_id: Option<String>,
    #[serde(alias = "chunkId", skip_serializing_if = "Option::is_none")]
    pub chunk_id: Option<String>,
    #[serde(rename = "debugId", skip_serializing_if = "Option::is_none")]
    pub debug_id: Option<String>,
    #[serde(flatten)]
    pub fields: BTreeMap<String, Value>,
}

impl SourceMapContent {
    fn apply_adjustment(&mut self, adjustment: SourceMap) -> Result<()> {
        let new_content = {
            let content = serde_json::to_string(&*self)?.into_bytes();
            let mut map = sourcemap::decode_slice(content.as_slice())
                .map_err(|err| anyhow!("Failed to parse sourcemap: {err}"))?;
            if let sourcemap::DecodedMap::Index(indexed) = &mut map {
                let replacement = indexed
                    .flatten()
                    .map_err(|err| anyhow!("Failed to flatten sourcemap: {err}"))?;
                map = sourcemap::DecodedMap::Regular(replacement);
            };
            let original = match &mut map {
                sourcemap::DecodedMap::Regular(m) => m,
                sourcemap::DecodedMap::Hermes(m) => m,
                sourcemap::DecodedMap::Index(_) => unreachable!(),
            };
            original.adjust_mappings(&adjustment);
            let mut content = content;
            content.clear();
            original.to_writer(&mut content)?;
            serde_json::from_slice::<SourceMapContent>(&content)?
        };
        let mut old = std::mem::replace(self, new_content);
        self.chunk_id = old.chunk_id.take();
        self.release_id = old.release_id.take();
        self.debug_id = old.debug_id.take();
        for (key, value) in old.fields {
            if key != "sections" {
                self.fields.entry(key).or_insert(value);
            }
        }
        Ok(())
    }
}

// posthog-cli asks for the content too. `adjust_mappings` reads only the adjustment's tokens, so
// the copy of the whole bundle inside the adjustment changes no written byte.
fn magic_adjustment(magic: &mut MagicString) -> Result<SourceMap> {
    let adjustment = magic
        .generate_map(GenerateDecodedMapOptions {
            include_content: false,
            ..Default::default()
        })
        .map_err(|err| anyhow!("Failed to generate source map: {err}"))?;
    SourceMap::from_slice(
        adjustment
            .to_string()
            .map_err(|err| anyhow!("Failed to serialize source map: {err}"))?
            .as_bytes(),
    )
    .map_err(|err| anyhow!("Failed to parse adjustment sourcemap: {err}"))
}

pub struct SourcePair {
    // Canonical, because hog reports this path and writes the bundle back to it.
    pub source_path: PathBuf,
    pub map_path: PathBuf,
    pub source: String,
    pub map: SourceMapContent,
    pub map_only: bool,
}

pub enum Unreadable {
    NoSourcemap,
    Skipped(String),
    Outside(PathBuf),
}

impl SourceMapContent {
    pub fn serialize(&self) -> Result<Vec<u8>> {
        Ok(serde_json::to_vec(self)?)
    }

    // A map without mappings, sources and names symbolicates nothing. An index map is empty only
    // when every section is, because its own top-level fields are always empty.
    pub fn is_empty(&self) -> bool {
        is_map_empty(|key| self.fields.get(key))
    }
}

fn is_map_empty<'a>(get: impl Fn(&str) -> Option<&'a Value>) -> bool {
    let mappings_empty = get("mappings")
        .and_then(Value::as_str)
        .is_none_or(str::is_empty);
    let sources_empty = get("sources")
        .and_then(Value::as_array)
        .is_none_or(Vec::is_empty);
    let names_empty = get("names")
        .and_then(Value::as_array)
        .is_none_or(Vec::is_empty);
    let sections_empty = get("sections")
        .and_then(Value::as_array)
        .is_none_or(|sections| sections.iter().all(is_section_empty));

    mappings_empty && sources_empty && names_empty && sections_empty
}

fn is_section_empty(section: &Value) -> bool {
    let Some(map) = section.get("map").and_then(Value::as_object) else {
        return true;
    };
    is_map_empty(|key| map.get(key))
}

// `roots` are the selected folders in canonical form, as `cleanup::canonical_roots` returns them.
pub fn read_pair(
    path: &Path,
    public_path_prefix: Option<&str>,
    roots: &[PathBuf],
) -> Result<SourcePair, Unreadable> {
    let skipped = |reason: String| Unreadable::Skipped(reason);

    let source_path = dunce::canonicalize(path).map_err(|error| {
        skipped(format!(
            "failed to read source: {}",
            node::message(&error, "lstat", path)
        ))
    })?;
    let source = node::read_text(&source_path)
        .map_err(|message| skipped(format!("failed to read source: {message}")))?;

    let map_path = find_sourcemap(
        &source_path,
        sourcemap_reference(&source),
        public_path_prefix,
    )
    .map_err(|_| skipped("the sourcemap reference is not valid UTF-8 once decoded".to_string()))?
    .ok_or(Unreadable::NoSourcemap)?;

    // Only hog: a bundle can name any file as its map, such as a file elsewhere on the machine or a
    // device like /dev/zero that never ends, and hog reads, rewrites and can delete that map. So a
    // map is opened only when it resolves inside a selected folder.
    match dunce::canonicalize(&map_path) {
        Ok(real_map_path) if is_within_roots(roots, &real_map_path) => {}
        Ok(real_map_path) => return Err(Unreadable::Outside(real_map_path)),
        Err(_) => return Err(Unreadable::Outside(map_path)),
    }

    let map: SourceMapContent = node::read(&map_path)
        .and_then(|bytes| serde_json::from_slice(&bytes).map_err(|error| error.to_string()))
        .map_err(|message| skipped(format!("failed to read sourcemap: {message}")))?;

    // posthog-cli would rewrite any JSON object the reference names, such as a settings file next
    // to the build.
    if !is_sourcemap(&map) {
        return Err(skipped(
            "the file its sourceMappingURL names isn't a sourcemap: it has no mappings".to_string(),
        ));
    }

    Ok(SourcePair {
        source_path,
        map_path,
        source,
        map,
        map_only: false,
    })
}

// Only hog: a map `bun build --compile` wrote has no bundle, so its source is a stub that names
// the debug id. Bun maps the frames itself, so PostHog reads only the map's sources.
pub fn read_map_only(path: &Path, roots: &[PathBuf]) -> Result<SourcePair, Unreadable> {
    let map_path = dunce::canonicalize(path).map_err(|error| {
        Unreadable::Skipped(format!(
            "failed to read sourcemap: {}",
            node::message(&error, "lstat", path)
        ))
    })?;
    // As in `read_pair`, hog uploads and can delete this map, so it must still be inside a selected
    // folder when it is read.
    if !is_within_roots(roots, &map_path) {
        return Err(Unreadable::Outside(map_path));
    }
    let bytes = sources::read_source_file(&map_path, MAX_READ_BYTES).map_err(|message| {
        Unreadable::Skipped(if message == sources::REFUSED_TOO_LARGE {
            "it is larger than 1 GiB, so hog doesn't read it.".to_string()
        } else {
            format!("failed to read sourcemap: {message}")
        })
    })?;
    let map: SourceMapContent = serde_json::from_slice(&bytes)
        .map_err(|error| Unreadable::Skipped(format!("failed to read sourcemap: {error}")))?;

    let composed = map.fields.contains_key(HERMES_FUNCTION_OFFSETS);
    let debug_id = match &map.debug_id {
        Some(debug_id) if is_map_only(&map_path, Some(debug_id.as_str()), composed) => {
            debug_id.clone()
        }
        _ => return Err(Unreadable::NoSourcemap),
    };
    if !is_sourcemap(&map) {
        return Err(Unreadable::Skipped(
            "it has no mappings, so it isn't a sourcemap.".to_string(),
        ));
    }
    Ok(SourcePair {
        source_path: map_path.clone(),
        map_path,
        source: format!("{DEBUG_ID_COMMENT}{debug_id}"),
        map,
        map_only: true,
    })
}

// Only hog: only a map beside an executable uploads alone. A leftover map stays skipped.
fn is_map_only(path: &Path, debug_id: Option<&str>, composed: bool) -> bool {
    path.extension()
        .is_some_and(|extension| extension == MAP_EXTENSION)
        && debug_id.is_some_and(|id| uuid::Uuid::parse_str(id).is_ok())
        && !composed
        && beside_executable(path)
}

// Bun names the map after `--outfile`: `app.map` beside `app`, or beside `app.exe` on Windows. Both
// names come from the map's own file name, so they stay in its folder: `..map` names none.
fn beside_executable(map: &Path) -> bool {
    let Some(stem) = map
        .file_stem()
        .filter(|stem| !matches!(stem.to_str(), Some("." | "..")))
    else {
        return false;
    };
    let mut windows = stem.to_os_string();
    windows.push(".exe");
    is_bun_executable(&map.with_file_name(stem)) || is_bun_executable(&map.with_file_name(windows))
}

// No sourcemap comes near this size, so a larger file, such as a sparse one, is never read.
const MAX_READ_BYTES: u64 = 1024 * 1024 * 1024;

// A file counts only when it is an ELF, Mach-O or PE program that `bun build --compile` wrote. So a
// map beside any other binary, or beside a file that only starts like one, never uploads alone or
// takes a native binary's place in the native upload. Discovery runs this for `--kind js` too, and
// for many maps at once, so it reads only the headers that lead to Bun's section and the end of
// that section, never the whole binary.
fn is_bun_executable(path: &Path) -> bool {
    let Some(mut file) = open_regular_file(path) else {
        return false;
    };
    let mut magic = [0u8; 4];
    file.read_exact(&mut magic).is_ok()
        && bun::has_program_magic(&magic)
        && bun::is_compiled_bun_program(&mut file)
}

// A Windows SDK value, because std passes custom flags to CreateFileW but names none of them.
#[cfg(windows)]
const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;

// Discovery never listed this file, so it can be a FIFO or a device, whose open or read blocks, or
// a symlink to one. It is opened without following a link or waiting, and read only when it is a
// regular file. On Windows a link can name a file on a network share, and following it makes
// Windows sign in to that server with the user's NTLM credentials. So the open stops at any reparse
// point, and `is_file` is false when that point is a symlink or a junction. Other reparse points,
// such as OneDrive placeholders, name no other file, so the probe still reads them.
fn open_regular_file(path: &Path) -> Option<fs::File> {
    let mut options = fs::OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW);
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        options.custom_flags(FILE_FLAG_OPEN_REPARSE_POINT);
    }
    let file = options.open(path).ok()?;
    file.metadata().ok()?.is_file().then_some(file)
}

// By path component, as `isInside` in hog/src/core/paths.ts, so a folder named `..maps` is inside.
pub(crate) fn is_within_roots(roots: &[PathBuf], path: &Path) -> bool {
    roots.iter().any(|root| {
        path.strip_prefix(root)
            .is_ok_and(|within| !within.as_os_str().is_empty())
    })
}

// A sourcemap always has `mappings`, or `sections` when it is an index map.
pub fn is_sourcemap(map: &SourceMapContent) -> bool {
    map.fields.contains_key("mappings") || map.fields.contains_key("sections")
}

#[derive(PartialEq, Eq)]
pub enum SourcemapStatus {
    Found,
    Missing,
    Unknown,
}

pub fn detect_sourcemap(path: &Path, public_path_prefix: Option<&str>) -> SourcemapStatus {
    let Ok(source) = node::read_text(path) else {
        return SourcemapStatus::Unknown;
    };

    if let Some(reference) = sourcemap_reference(&source) {
        return match find_sourcemap(path, Some(reference), public_path_prefix) {
            Ok(Some(_)) => SourcemapStatus::Found,
            _ => SourcemapStatus::Unknown,
        };
    }

    let adjacent = path.with_added_extension("map");
    match adjacent.symlink_metadata() {
        Ok(meta) if !meta.is_symlink() || matches!(adjacent.try_exists(), Ok(true)) => {
            SourcemapStatus::Found
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => SourcemapStatus::Missing,
        _ => SourcemapStatus::Unknown,
    }
}

// posthog-cli refuses to upload a Hermes map without this key, so it is what tells the map the
// Hermes compiler composed apart from Metro's packager map.
const HERMES_FUNCTION_OFFSETS: &str = "x_hermes_function_offsets";

#[derive(Default)]
pub struct MapKind {
    pub composed: bool,
    pub map_only: bool,
}

pub fn probe_map(path: &Path) -> MapKind {
    let Some(probe) = sources::read_source_file(path, MAX_READ_BYTES)
        .ok()
        .and_then(|bytes| serde_json::from_slice::<MapProbe>(&bytes).ok())
    else {
        return MapKind::default();
    };
    MapKind {
        composed: probe.composed,
        map_only: is_map_only(path, probe.debug_id.as_deref(), probe.composed),
    }
}

// Discovery asks this of every `.map` in a build, so values other than the debug id are skipped,
// not built. It fails where reading a `SourceMapContent` fails, so both agree on what is a map.
struct MapProbe {
    composed: bool,
    debug_id: Option<String>,
}

impl<'de> Deserialize<'de> for MapProbe {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserializer.deserialize_map(MapProbeVisitor)
    }
}

struct MapProbeVisitor;

impl<'de> Visitor<'de> for MapProbeVisitor {
    type Value = MapProbe;

    fn expecting(&self, formatter: &mut std::fmt::Formatter) -> std::fmt::Result {
        formatter.write_str("a sourcemap object")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<MapProbe, A::Error> {
        let mut typed_seen = [false; 3];
        let mut composed = false;
        let mut debug_id = None;
        while let Some(key) = map.next_key::<String>()? {
            let typed = match key.as_str() {
                "release_id" => Some(0),
                "chunk_id" | "chunkId" => Some(1),
                "debugId" => Some(2),
                _ => None,
            };

            match typed {
                Some(index) => {
                    if std::mem::replace(&mut typed_seen[index], true) {
                        return Err(de::Error::custom(format!("duplicate field `{key}`")));
                    }
                    let value = map.next_value::<Option<String>>()?;
                    if key == "debugId" {
                        debug_id = value;
                    }
                }
                None => {
                    composed |= key == HERMES_FUNCTION_OFFSETS;
                    map.next_value::<IgnoredAny>()?;
                }
            }
        }
        Ok(MapProbe { composed, debug_id })
    }
}

impl SourcePair {
    fn comment_value(&self, prefix: &str) -> Option<String> {
        self.source
            .lines()
            .rev()
            .find(|line| line.starts_with(prefix))
            .and_then(|line| line.split_once('=').map(|(_, value)| value.to_string()))
    }

    pub fn chunk_id(&self) -> Option<String> {
        self.comment_value(CHUNK_ID_COMMENT)
    }

    pub fn source_debug_id(&self) -> Option<String> {
        self.comment_value(DEBUG_ID_COMMENT)
    }

    pub fn bun_pragma(&self) -> Option<&str> {
        let first = self.source.lines().next()?;
        let flags = first.strip_prefix(BUN_PRAGMA)?;
        (flags.is_empty() || flags.starts_with(' ')).then_some(first)
    }

    // The chunk's own comment wins, because several chunks can share one sourcemap.
    pub fn debug_id(&self) -> Option<String> {
        self.source_debug_id().or_else(|| self.map.debug_id.clone())
    }

    // The two snippets differ in length, so which one a bundle carries decides every generated
    // column its sourcemap records.
    pub fn has_release_snippet(&self, chunk_id: &str) -> bool {
        find_release_snippet(&self.source, chunk_id).is_some()
    }

    pub fn injected_release_id(&self) -> Option<String> {
        let chunk_id = self.chunk_id()?;
        let span = find_release_snippet(&self.source, &chunk_id)?;
        serde_json::from_str(&self.source[span.release_id_start..span.release_id_end]).ok()
    }

    pub fn add_chunk_id(&mut self, chunk_id: &str, release_id: Option<&str>) -> Result<()> {
        if self.chunk_id().is_some() {
            return Err(anyhow!("Chunk ID already set"));
        }
        let mut magic = MagicString::new(&self.source);
        magic
            .prepend(&build_code_snippet(chunk_id, release_id)?)
            .map_err(|err| anyhow!("Failed to prepend code snippet: {err}"))?;
        magic
            .append(&CHUNKID_COMMENT_PREFIX.replace(CHUNKID_PLACEHOLDER, chunk_id))
            .map_err(|err| anyhow!("Failed to append chunk comment: {err}"))?;
        let adjustment = magic_adjustment(&mut magic)?;
        self.source = magic.to_string();
        if self.map.chunk_id.is_none() {
            self.map.apply_adjustment(adjustment)?;
            self.map.chunk_id = Some(chunk_id.to_string());
        }
        Ok(())
    }

    pub fn remove_chunk_id(&mut self, chunk_id: &str) -> Result<()> {
        if self.chunk_id().as_deref() != Some(chunk_id) {
            return Err(anyhow!("Chunk ID mismatch"));
        }
        let mut magic = MagicString::new(&self.source);
        let chunk_comment = CHUNKID_COMMENT_PREFIX.replace(CHUNKID_PLACEHOLDER, chunk_id);
        if let Some(start) = self.source.find(&chunk_comment) {
            magic
                .remove(start as i64, (start + chunk_comment.len()) as i64)
                .map_err(|err| anyhow!("Failed to remove chunk comment: {err}"))?;
        }
        let code_snippet = substitute_chunk_id(CODE_SNIPPET_TEMPLATE, chunk_id)?;
        if let Some(start) = self.source.find(&code_snippet) {
            magic
                .remove(start as i64, (start + code_snippet.len()) as i64)
                .map_err(|err| anyhow!("Failed to remove code snippet {err}"))?;
        } else if let Some(span) = find_release_snippet(&self.source, chunk_id) {
            magic
                .remove(span.start as i64, span.end as i64)
                .map_err(|err| anyhow!("Failed to remove code snippet {err}"))?;
        }
        let adjustment = magic_adjustment(&mut magic)?;
        self.source = magic.to_string();
        self.map.apply_adjustment(adjustment)?;
        self.map.chunk_id = None;
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    Injected,
    ReleaseUpdated,
    Unchanged,
}

fn adopted_debug_id(pair: &SourcePair, warnings: &mut Vec<String>) -> Option<String> {
    let display = pair.source_path.display();
    let source_id = pair.source_debug_id();
    let id = source_id.clone().or_else(|| pair.map.debug_id.clone())?;
    if let (Some(source_id), Some(map_id)) = (&source_id, &pair.map.debug_id) {
        if source_id != map_id {
            warnings.push(format!(
                "{display}: the chunk and its sourcemap have different debug ids. Using the chunk's."
            ));
        }
    }
    if uuid::Uuid::parse_str(&id).is_ok() {
        return Some(id);
    }
    warnings.push(format!(
        "{display}: ignoring the malformed debug id {} and deriving a chunk id from the content.",
        js_string(&id)
    ));
    None
}

// `JSON.stringify` of a string. serde_json escapes the same characters except U+2028 and U+2029,
// which neither escapes, and lone surrogates, which a Rust string cannot hold.
fn js_string(text: &str) -> String {
    serde_json::to_string(text).expect("a string serializes")
}

// Only hog: Bun stops running a CommonJS or bytecode bundle with code above its first line. Such a
// bundle keeps its bytes and uploads under Bun's debug id, which posthog-node reads from the file.
fn kept_bun_bundle(pair: &SourcePair, warnings: &mut Vec<String>) -> Option<String> {
    let pragma = pair.bun_pragma()?;
    if pair.chunk_id().is_some() || !(pragma.contains(" @bun-cjs") || pragma.contains(" @bytecode"))
    {
        return None;
    }
    let debug_id = pair
        .debug_id()
        .filter(|id| uuid::Uuid::parse_str(id).is_ok())?;
    warnings.push(format!(
        "{}: Bun stops running this bundle when code goes above its first line, so hog leaves it as it is. It uploads under its debug id {debug_id}.",
        pair.source_path.display()
    ));
    Some(debug_id)
}

pub fn inject_event_mode(
    pair: &mut SourcePair,
    release_id: Option<&str>,
    warnings: &mut Vec<String>,
) -> Result<(Action, String)> {
    if let Some(debug_id) = kept_bun_bundle(pair, warnings) {
        return Ok((Action::Unchanged, debug_id));
    }
    let Some(existing) = pair.chunk_id() else {
        let chunk_id = adopted_debug_id(pair, warnings).unwrap_or_else(|| {
            uuid::Uuid::new_v5(&CHUNK_ID_NAMESPACE, pair.source.as_bytes()).to_string()
        });
        pair.add_chunk_id(&chunk_id, release_id)?;
        return Ok((Action::Injected, chunk_id));
    };
    let Some(release_id) = release_id else {
        return Ok((Action::Unchanged, existing));
    };
    if pair.injected_release_id().as_deref() == Some(release_id) {
        return Ok((Action::Unchanged, existing));
    }
    pair.remove_chunk_id(&existing)?;
    pair.add_chunk_id(&existing, Some(release_id))?;
    Ok((Action::ReleaseUpdated, existing))
}

// A pair whose release changed gets a new chunk id, because PostHog binds a symbol set to one
// release. A Bun bundle that must keep its bytes still takes the release in its map.
pub fn inject_symbol_set_mode(
    pair: &mut SourcePair,
    release_id: Option<&str>,
    now: &uuid::Timestamp,
    warnings: &mut Vec<String>,
) -> Result<(Action, String)> {
    if let Some(debug_id) = kept_bun_bundle(pair, warnings) {
        if pair.map.release_id.as_deref() == release_id {
            return Ok((Action::Unchanged, debug_id));
        }
        pair.map.release_id = release_id.map(str::to_string);
        return Ok((Action::ReleaseUpdated, debug_id));
    }
    let existing = pair.chunk_id();
    if let Some(existing) = &existing {
        if pair.map.release_id.as_deref() == release_id {
            return Ok((Action::Unchanged, existing.clone()));
        }
    }

    let chunk_id = uuid::Uuid::new_v7(*now).to_string();
    pair.map.release_id = release_id.map(str::to_string);
    if let Some(existing) = &existing {
        pair.remove_chunk_id(existing)?;
    }
    pair.add_chunk_id(&chunk_id, None)?;

    let action = if existing.is_some() {
        Action::ReleaseUpdated
    } else {
        Action::Injected
    };
    Ok((action, chunk_id))
}

pub fn sourcemap_reference(source: &str) -> Option<&str> {
    source.lines().rev().find_map(|line| {
        let line = line.trim();
        SOURCEMAP_REFERENCE_PREFIXES
            .iter()
            .find_map(|prefix| line.strip_prefix(prefix))
    })
}

// Node's `path.join`: joins, then folds `.` and `..` without touching the disk. hog reports and
// rewrites the map at this path, so it must be spelled the way hog spells it.
fn node_join(folder: &Path, relative: &str) -> PathBuf {
    let joined = folder.join(relative);
    let mut out: Vec<Component> = Vec::new();
    for component in joined.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir => match out.last() {
                Some(Component::Normal(_)) => {
                    out.pop();
                }
                Some(Component::RootDir) | Some(Component::Prefix(_)) => {}
                _ => out.push(component),
            },
            other => out.push(other),
        }
    }
    out.iter().collect()
}

// Err means the decoded reference is not valid UTF-8.
pub fn find_sourcemap(
    source_path: &Path,
    reference: Option<&str>,
    public_path_prefix: Option<&str>,
) -> Result<Option<PathBuf>, ()> {
    let folder = source_path.parent().unwrap_or(Path::new(""));
    let mut candidates = Vec::new();
    if let Some(reference) = reference {
        let decoded = urlencoding::decode(reference).map_err(|_| ())?;
        let resolve = |path: &str| {
            if Path::new(path).is_absolute() {
                PathBuf::from(path)
            } else {
                node_join(folder, path)
            }
        };
        candidates.push(resolve(&decoded));
        if let Some(prefix) = public_path_prefix {
            for prefix in [prefix.to_string(), format!("{prefix}/")] {
                if let Some(rest) = decoded.strip_prefix(prefix.as_str()) {
                    candidates.push(resolve(rest));
                }
            }
        }
    }
    candidates.push(source_path.with_added_extension("map"));
    Ok(candidates.into_iter().find(|candidate| candidate.exists()))
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use crate::native;
    use std::{ffi::CString, os::unix::ffi::OsStrExt, sync::mpsc, thread, time::Duration};

    const MAP: &str = r#"{"version":3,"sources":["a.ts"],"names":[],"mappings":"AAAA"}"#;
    const READ_TIMEOUT: Duration = Duration::from_secs(10);
    const FIFO_MODE: libc::mode_t = 0o600;

    fn scratch() -> PathBuf {
        let folder = std::env::temp_dir().join(format!("hog-worker-pair-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&folder).expect("the scratch folder is created");
        dunce::canonicalize(folder).unwrap()
    }

    fn make_fifo(path: &Path) {
        let name = CString::new(path.as_os_str().as_bytes()).unwrap();
        assert_eq!(unsafe { libc::mkfifo(name.as_ptr(), FIFO_MODE) }, 0);
    }

    // Opening a FIFO to read blocks until a writer opens it, and /dev/zero never ends, so a worker
    // that opened either would never answer. The call runs on a thread to fail the test instead, and
    // None means it timed out.
    fn in_time<T: Send + 'static>(call: impl FnOnce() -> T + Send + 'static) -> Option<T> {
        let (send, receive) = mpsc::channel();
        thread::spawn(move || {
            let _ = send.send(call());
        });

        receive.recv_timeout(READ_TIMEOUT).ok()
    }

    fn read_bundle(bundle: &Path, roots: &[PathBuf]) -> Option<Result<SourcePair, Unreadable>> {
        let (bundle, roots) = (bundle.to_path_buf(), roots.to_vec());
        in_time(move || read_pair(&bundle, None, &roots))
    }

    #[test]
    fn a_map_outside_the_roots_is_never_opened() {
        let folder = scratch();
        let dist = folder.join("dist");
        fs::create_dir(&dist).unwrap();
        fs::write(folder.join("outside.js.map"), MAP).unwrap();
        std::os::unix::fs::symlink(folder.join("outside.js.map"), dist.join("link.js.map"))
            .unwrap();
        make_fifo(&folder.join("map.fifo"));
        let bundle = dist.join("a.js");

        let cases = [
            ("/dev/zero", PathBuf::from("/dev/zero")),
            ("../map.fifo", folder.join("map.fifo")),
            ("../outside.js.map", folder.join("outside.js.map")),
            ("link.js.map", folder.join("outside.js.map")),
        ];
        for (reference, expected) in cases {
            fs::write(&bundle, format!("a();\n//# sourceMappingURL={reference}\n")).unwrap();

            match read_bundle(&bundle, std::slice::from_ref(&dist)) {
                Some(Err(Unreadable::Outside(path))) => assert_eq!(path, expected, "{reference}"),
                None => panic!("read_pair opened {reference} and never answered"),
                Some(_) => panic!("{reference} should resolve outside the roots"),
            }
        }

        fs::write(dist.join("a.js.map"), MAP).unwrap();
        fs::write(&bundle, "a();\n//# sourceMappingURL=a.js.map\n").unwrap();
        let inside = read_bundle(&bundle, std::slice::from_ref(&dist));

        assert!(matches!(inside, Some(Ok(pair)) if pair.map_path == dist.join("a.js.map")));
        fs::remove_dir_all(folder).unwrap();
    }

    const COMPILED_MAP: &str = r#"{"version":3,"sources":["src/index.ts"],"sourcesContent":["main()"],"names":[],"mappings":"AAAA","debugId":"0DEC47A8FA89B47E64756E2164756E21"}"#;

    // None means the probe never answered.
    fn probe(map: &Path) -> Option<bool> {
        let map = map.to_path_buf();
        in_time(move || probe_map(&map).map_only)
    }

    #[test]
    fn the_executable_beside_a_map_counts_only_as_a_compiled_bun_program_in_a_regular_file() {
        let folder = scratch();
        make_fifo(&folder.join("pipe"));
        fs::write(
            folder.join("compiled"),
            native::test_support::compiled_bun_elf(),
        )
        .unwrap();
        fs::write(
            folder.join("runtime"),
            native::test_support::bun_runtime_elf(),
        )
        .unwrap();
        fs::write(folder.join("malformed"), malformed_bun_elf()).unwrap();
        let app = bun::test_support::bun_app();
        fs::write(
            folder.join("macos"),
            bun::test_support::macho_with_bun_section(&app),
        )
        .unwrap();
        fs::write(
            folder.join("windows"),
            bun::test_support::pe_with_bun_section(&app),
        )
        .unwrap();
        fs::write(
            folder.join("universal"),
            bun::test_support::universal_macho(&[
                bun::test_support::macho_with_bun_section(&[0; 64]),
                bun::test_support::macho_with_bun_section(&app),
            ]),
        )
        .unwrap();
        fs::write(
            folder.join("repeating"),
            bun::test_support::universal_macho_repeating_one_slice(),
        )
        .unwrap();
        fs::write(
            folder.join("past-slice"),
            bun::test_support::universal_macho_with_section_past_its_slice(),
        )
        .unwrap();
        fs::write(folder.join("mz"), b"MZ, and no PE headers after it").unwrap();
        fs::write(
            folder.join("stalling"),
            bun::test_support::macho_with_a_command_that_never_advances(),
        )
        .unwrap();

        for (case, place, expected) in [
            ("a compiled Bun program", Place::Copy("compiled"), true),
            (
                "a compiled Bun program for macOS",
                Place::Copy("macos"),
                true,
            ),
            (
                "a compiled Bun program for Windows",
                Place::Copy("windows"),
                true,
            ),
            (
                "a universal program with a compiled Bun slice",
                Place::Copy("universal"),
                true,
            ),
            ("an ordinary ELF binary", Place::Copy("runtime"), false),
            (
                "a file that only starts like a Windows program",
                Place::Copy("mz"),
                false,
            ),
            (
                "a Mach-O file whose load command never advances",
                Place::Copy("stalling"),
                false,
            ),
            (
                "a universal file that repeats one slice 200,000 times",
                Place::Copy("repeating"),
                false,
            ),
            (
                "a universal file whose Bun section lies past its slice",
                Place::Copy("past-slice"),
                false,
            ),
            (
                "a binary whose Bun section is past its end",
                Place::Copy("malformed"),
                false,
            ),
            ("a FIFO", Place::Fifo, false),
            ("a symlink to a FIFO", Place::Link("pipe"), false),
            (
                "a symlink to a compiled Bun program",
                Place::Link("compiled"),
                false,
            ),
        ] {
            let build = folder.join(case.replace(' ', "-"));
            fs::create_dir(&build).unwrap();
            fs::write(build.join("app.map"), COMPILED_MAP).unwrap();
            match place {
                Place::Copy(name) => {
                    fs::copy(folder.join(name), build.join("app")).unwrap();
                }
                Place::Fifo => make_fifo(&build.join("app")),
                Place::Link(name) => {
                    std::os::unix::fs::symlink(folder.join(name), build.join("app")).unwrap()
                }
            }

            assert_eq!(probe(&build.join("app.map")), Some(expected), "{case}");
        }
        fs::remove_dir_all(folder).unwrap();
    }

    // A compiled Bun program whose `.bun` section header points past the end of the file.
    fn malformed_bun_elf() -> Vec<u8> {
        let mut file = native::test_support::compiled_bun_elf();
        let headers = u64::from_le_bytes(file[40..48].try_into().unwrap()) as usize;
        let bun_offset = headers + 64 + 24;
        let past_end = (file.len() as u64 + 4096).to_le_bytes();
        file[bun_offset..bun_offset + 8].copy_from_slice(&past_end);
        file
    }

    enum Place {
        Copy(&'static str),
        Fifo,
        Link(&'static str),
    }

    #[test]
    fn a_map_only_pair_is_read_only_from_a_regular_sourcemap_inside_the_roots() {
        let folder = scratch();
        let (dist, outside) = (folder.join("dist"), folder.join("outside"));
        for build in [&dist, &outside] {
            fs::create_dir(build).unwrap();
            fs::write(build.join("app"), native::test_support::compiled_bun_elf()).unwrap();
        }
        fs::write(outside.join("app.map"), COMPILED_MAP).unwrap();
        std::os::unix::fs::symlink(outside.join("app.map"), dist.join("app.map")).unwrap();

        let roots = std::slice::from_ref(&dist);
        assert!(matches!(
            read_map_only(&dist.join("app.map"), roots),
            Err(Unreadable::Outside(path)) if path == outside.join("app.map")
        ));

        fs::remove_file(dist.join("app.map")).unwrap();
        fs::write(
            dist.join("app.map"),
            COMPILED_MAP.replace(r#","mappings":"AAAA""#, ""),
        )
        .unwrap();
        assert!(matches!(
            read_map_only(&dist.join("app.map"), roots),
            Err(Unreadable::Skipped(reason)) if reason.contains("isn't a sourcemap")
        ));

        // A FIFO can replace the map after discovery listed it.
        fs::remove_file(dist.join("app.map")).unwrap();
        make_fifo(&dist.join("app.map"));
        let (fifo, fifo_roots) = (dist.join("app.map"), roots.to_vec());
        assert!(matches!(
            in_time(move || read_map_only(&fifo, &fifo_roots)),
            Some(Err(Unreadable::Skipped(reason))) if reason.contains("not a regular file")
        ));
        assert_eq!(probe(&dist.join("app.map")), Some(false));
        fs::remove_file(dist.join("app.map")).unwrap();

        fs::write(dist.join("app.map"), COMPILED_MAP).unwrap();
        assert!(read_map_only(&dist.join("app.map"), roots).is_ok_and(|pair| pair.map_only));
        fs::remove_dir_all(folder).unwrap();
    }
}
