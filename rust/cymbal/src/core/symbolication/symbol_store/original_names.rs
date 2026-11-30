use std::{
    collections::{hash_map::Entry, HashMap},
    sync::{Arc, LazyLock},
};

use regex::Regex;
use sourcemap::{DecodedMap, RawToken, SourceMap, SourceView};

// Bun's minifier renames identifiers but writes an empty `names` array, so the cache writer
// resolves every scope to its minified name (`e` instead of `buildGreeting`). Bun still maps each
// renamed identifier to the first character of the original identifier, so the original name can
// be read from `sourcesContent` at that position. Maps that carry any name keep the existing path.
static EMPTY_NAMES: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#""names"\s*:\s*\[\s*\]"#).unwrap());

const KEYWORDS: &[&str] = &[
    "abstract",
    "async",
    "await",
    "break",
    "case",
    "catch",
    "class",
    "const",
    "continue",
    "debugger",
    "declare",
    "default",
    "delete",
    "do",
    "else",
    "enum",
    "export",
    "extends",
    "false",
    "finally",
    "for",
    "function",
    "if",
    "implements",
    "import",
    "in",
    "instanceof",
    "interface",
    "let",
    "new",
    "null",
    "override",
    "private",
    "protected",
    "public",
    "readonly",
    "return",
    "static",
    "super",
    "switch",
    "this",
    "throw",
    "true",
    "try",
    "typeof",
    "var",
    "void",
    "while",
    "with",
    "yield",
];

pub fn add_names_from_sources(minified_source: &str, sourcemap: &str) -> Option<String> {
    if !EMPTY_NAMES.is_match(sourcemap) {
        return None;
    }
    let Ok(DecodedMap::Regular(map)) = sourcemap::decode_slice(sourcemap.as_bytes()) else {
        return None;
    };
    if map.get_name_count() > 0 {
        return None;
    }

    let generated_view = SourceView::new(Arc::from(minified_source));
    let mut generated = Columns::new(&generated_view);
    let mut originals: HashMap<u32, Columns> = HashMap::new();
    let mut names: Vec<Arc<str>> = Vec::new();
    let mut name_ids: HashMap<&str, u32> = HashMap::new();
    let mut tokens: Vec<RawToken> = Vec::with_capacity(map.get_token_count() as usize);
    for token in map.tokens() {
        let mut raw = token.get_raw_token();
        if let Some(name) = original_name(&mut generated, &mut originals, &map, &raw) {
            raw.name_id = *name_ids.entry(name).or_insert_with(|| {
                names.push(Arc::from(name));
                (names.len() - 1) as u32
            });
        }
        tokens.push(raw);
    }
    if names.is_empty() {
        return None;
    }

    // `sources()` already applies `sourceRoot`, so the rebuilt map leaves the root unset.
    let sources: Vec<Arc<str>> = map.sources().map(Arc::from).collect();
    let sources_content: Vec<Option<Arc<str>>> = (0..map.get_source_count())
        .map(|id| map.get_source_contents(id).map(Arc::from))
        .collect();
    let file: Option<Arc<str>> = map.get_file().map(Arc::from);
    let named = SourceMap::new(file, tokens, names, sources, Some(sources_content));

    let mut out = Vec::new();
    named.to_writer(&mut out).ok()?;
    String::from_utf8(out).ok()
}

fn original_name<'a>(
    generated: &mut Columns<'_>,
    originals: &mut HashMap<u32, Columns<'a>>,
    map: &'a SourceMap,
    token: &RawToken,
) -> Option<&'a str> {
    let original_source = match originals.entry(token.src_id) {
        Entry::Occupied(entry) => entry.into_mut(),
        Entry::Vacant(entry) => entry.insert(Columns::new(map.get_source_view(token.src_id)?)),
    };
    let renamed = leading_identifier(generated.text_from(token.dst_line, token.dst_col)?)?;
    let original = leading_identifier(original_source.text_from(token.src_line, token.src_col)?)?;

    let is_rename =
        renamed != original && !KEYWORDS.contains(&renamed) && !KEYWORDS.contains(&original);
    is_rename.then_some(original)
}

// A minified bundle keeps its code on a few very long lines, so a scan from the start of the line
// for each token on it would take quadratic time.
struct Columns<'a> {
    view: &'a SourceView,
    lines: HashMap<u32, Option<Vec<u32>>>,
}

impl<'a> Columns<'a> {
    fn new(view: &'a SourceView) -> Self {
        Self {
            view,
            lines: HashMap::new(),
        }
    }

    fn text_from(&mut self, line: u32, col: u32) -> Option<&'a str> {
        let text = self.view.get_line(line)?;
        let offsets = self
            .lines
            .entry(line)
            .or_insert_with(|| utf16_offsets(text));
        let byte_offset = match offsets {
            None => col as usize,
            Some(offsets) => *offsets.get(col as usize)? as usize,
        };
        text.get(byte_offset..)
    }
}

fn utf16_offsets(line: &str) -> Option<Vec<u32>> {
    if line.is_ascii() {
        return None;
    }
    let mut offsets = Vec::with_capacity(line.len() + 1);
    for (byte_offset, ch) in line.char_indices() {
        offsets.push(byte_offset as u32);
        if ch.len_utf16() == 2 {
            offsets.push(u32::MAX);
        }
    }
    offsets.push(line.len() as u32);
    Some(offsets)
}

fn leading_identifier(text: &str) -> Option<&str> {
    let mut chars = text.char_indices();
    let (_, first) = chars.next()?;
    if !(first.is_alphabetic() || first == '_' || first == '$') {
        return None;
    }
    let end = chars
        .find(|&(_, ch)| !(ch.is_alphanumeric() || ch == '_' || ch == '$'))
        .map_or(text.len(), |(offset, _)| offset);
    Some(&text[..end])
}

#[cfg(test)]
mod test {
    use super::add_names_from_sources;

    #[test]
    fn maps_that_already_have_names_are_left_alone() {
        let named = r#"{"version":3,"sources":["a.js"],"sourcesContent":["function longName() {}"],"names":["longName"],"mappings":"AAAA,SAASA"}"#;

        assert_eq!(add_names_from_sources("function a(){}", named), None);
    }

    #[test]
    fn original_columns_count_utf16_code_units() {
        let minified = r#"// @bun
function n(r){if(!r)throw Error("\uD83D\uDC4B");return r}console.log(n(""));export{n as buildGreeting};
"#;
        let sourcemap = r#"{"version":3,"sources":["../src/index.ts"],"sourcesContent":["const wave = '👋'; export function buildGreeting(name: string): string { if (!name) throw new Error(wave); return name }\nconsole.log(buildGreeting(''))\n"],"mappings":";AAA0B,SAAS,CAAa,CAAC,EAAsB,CAAE,GAAI,CAAC,EAAM,MAAU,MAAjF,cAA2F,EAAG,OAAO,EAClH,QAAQ,IAAI,EAAc,EAAE,CAAC","names":[]}"#;

        let named = add_names_from_sources(minified, sourcemap).unwrap();
        let named = sourcemap::SourceMap::from_slice(named.as_bytes()).unwrap();
        let scope_name_token = named.lookup_token(1, 9).unwrap();
        assert_eq!(scope_name_token.get_name(), Some("buildGreeting"));
    }
}
