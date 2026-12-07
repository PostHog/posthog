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

// A token points at the start of an identifier, so without a cap every token on one long line of
// identifier characters would scan to the end of the line and keep its own name. Real identifiers
// are far shorter, so a longer one stays unnamed.
const MAX_IDENTIFIER_BYTES: usize = 256;
// The scans and the names stay within a small multiple of what decoding the map costs. A map that
// needs more keeps its scopes as Bun named them.
const SCAN_BYTES_PER_TOKEN: usize = 64;
const MIN_SCAN_BYTES: usize = 1024 * 1024;
const MAX_NAME_BYTES: usize = 16 * 1024 * 1024;
// `SourceView::get_line` keeps an 8-byte line end for every line up to the one it returns.
const LINE_INDEX_BYTES: usize = 8;
// ECMAScript also allows these two in an identifier after its first character.
const ZERO_WIDTH_NON_JOINER: char = '\u{200C}';
const ZERO_WIDTH_JOINER: char = '\u{200D}';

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
    // sourcemap's writer panics on a range token past the 16th of a line, and Bun writes none.
    if map.get_name_count() > 0 || map.tokens().any(|token| token.is_range()) {
        return None;
    }
    // `sources()` puts `sourceRoot` in front of every entry, and the rewrite copies, writes and parses
    // those paths again. A long root over many entries would make that larger than the map itself.
    if map.sources().map(str::len).sum::<usize>() > sourcemap.len() {
        return None;
    }

    let generated_view = SourceView::new(Arc::from(minified_source));
    let mut generated = Columns::new(&generated_view);
    let mut originals: HashMap<u32, Columns> = HashMap::new();
    let mut names: Vec<Arc<str>> = Vec::new();
    let mut name_ids: HashMap<&str, u32> = HashMap::new();
    let mut name_bytes = 0;
    let mut scan_budget = (map.get_token_count() as usize)
        .saturating_mul(SCAN_BYTES_PER_TOKEN)
        .max(MIN_SCAN_BYTES);
    let mut tokens: Vec<RawToken> = Vec::with_capacity(map.get_token_count() as usize);
    for token in map.tokens() {
        let mut raw = token.get_raw_token();
        let Ok(name) = original_name(&mut generated, &mut originals, &map, &raw, &mut scan_budget)
        else {
            return None;
        };
        if let Some(name) = name {
            raw.name_id = match name_ids.entry(name) {
                Entry::Occupied(entry) => *entry.get(),
                Entry::Vacant(entry) => {
                    name_bytes += name.len();
                    if name_bytes > MAX_NAME_BYTES {
                        return None;
                    }
                    names.push(Arc::from(name));
                    *entry.insert((names.len() - 1) as u32)
                }
            };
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

struct OutOfBudget;

fn original_name<'a>(
    generated: &mut Columns<'_>,
    originals: &mut HashMap<u32, Columns<'a>>,
    map: &'a SourceMap,
    token: &RawToken,
    scan_budget: &mut usize,
) -> Result<Option<&'a str>, OutOfBudget> {
    let original_source = match originals.entry(token.src_id) {
        Entry::Occupied(entry) => entry.into_mut(),
        Entry::Vacant(entry) => match map.get_source_view(token.src_id) {
            Some(view) => entry.insert(Columns::new(view)),
            None => return Ok(None),
        },
    };
    let Some(generated_text) = generated.text_from(token.dst_line, token.dst_col, scan_budget)?
    else {
        return Ok(None);
    };
    let Some(renamed) = leading_identifier(generated_text, scan_budget)? else {
        return Ok(None);
    };
    let Some(original_text) =
        original_source.text_from(token.src_line, token.src_col, scan_budget)?
    else {
        return Ok(None);
    };
    let Some(original) = leading_identifier(original_text, scan_budget)? else {
        return Ok(None);
    };

    let is_rename =
        renamed != original && !KEYWORDS.contains(&renamed) && !KEYWORDS.contains(&original);
    Ok(is_rename.then_some(original))
}

// A minified bundle keeps its code on a few very long lines, so a scan from the start of the line
// for each token on it would take quadratic time.
struct Columns<'a> {
    view: &'a SourceView,
    lines: HashMap<u32, Option<Vec<u32>>>,
    // `get_line` has indexed every line below this one.
    indexed_lines: u32,
}

impl<'a> Columns<'a> {
    fn new(view: &'a SourceView) -> Self {
        Self {
            view,
            lines: HashMap::new(),
            indexed_lines: 0,
        }
    }

    fn text_from(
        &mut self,
        line: u32,
        col: u32,
        scan_budget: &mut usize,
    ) -> Result<Option<&'a str>, OutOfBudget> {
        // A token can name any line, even one past the end of the source, and `get_line` indexes
        // every line up to it first. So the lines it has not indexed yet count against the scan
        // budget before it runs.
        if line >= self.indexed_lines {
            let new_lines = (line - self.indexed_lines) as usize + 1;
            *scan_budget = scan_budget
                .checked_sub(new_lines.saturating_mul(LINE_INDEX_BYTES))
                .ok_or(OutOfBudget)?;
            self.indexed_lines = line.saturating_add(1);
        }
        let Some(text) = self.view.get_line(line) else {
            return Ok(None);
        };
        let offsets = match self.lines.entry(line) {
            Entry::Occupied(entry) => entry.into_mut(),
            // Indexing a non-ASCII line reads all of it and keeps 4 bytes per character, so it
            // counts against the scan budget.
            Entry::Vacant(entry) => {
                if !text.is_ascii() {
                    *scan_budget = scan_budget.checked_sub(text.len()).ok_or(OutOfBudget)?;
                }
                entry.insert(utf16_offsets(text))
            }
        };
        let byte_offset = match offsets {
            None => col as usize,
            Some(offsets) => match offsets.get(col as usize) {
                Some(&offset) => offset as usize,
                None => return Ok(None),
            },
        };
        Ok(text.get(byte_offset..))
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

// unicode-ident follows the XID properties, which differ from the ID properties ECMAScript names
// only in a few characters that NFKC normalization changes.
fn is_identifier_start(ch: char) -> bool {
    ch == '$' || ch == '_' || unicode_ident::is_xid_start(ch)
}

fn is_identifier_part(ch: char) -> bool {
    ch == '$'
        || ch == ZERO_WIDTH_NON_JOINER
        || ch == ZERO_WIDTH_JOINER
        || unicode_ident::is_xid_continue(ch)
}

fn leading_identifier<'t>(
    text: &'t str,
    scan_budget: &mut usize,
) -> Result<Option<&'t str>, OutOfBudget> {
    let mut chars = text.char_indices();
    let Some((_, first)) = chars.next() else {
        return Ok(None);
    };
    if !is_identifier_start(first) {
        return Ok(None);
    }
    let end = chars
        .take_while(|&(offset, _)| offset <= MAX_IDENTIFIER_BYTES)
        .find(|&(_, ch)| !is_identifier_part(ch))
        .map(|(offset, _)| offset)
        .or((text.len() <= MAX_IDENTIFIER_BYTES).then_some(text.len()));
    *scan_budget = scan_budget
        .checked_sub(end.unwrap_or(MAX_IDENTIFIER_BYTES))
        .ok_or(OutOfBudget)?;
    Ok(end.map(|end| &text[..end]))
}

#[cfg(test)]
mod test {
    use sourcemap::{SourceMap, SourceMapBuilder};

    use super::add_names_from_sources;

    const BUN_MINIFIED: &str = r#"// @bun
function n(r){if(!r)throw Error("\uD83D\uDC4B");return r}console.log(n(""));export{n as buildGreeting};
"#;
    const BUN_MAP: &str = r#"{"version":3,"sources":["../src/index.ts"],"sourcesContent":["const wave = '👋'; export function buildGreeting(name: string): string { if (!name) throw new Error(wave); return name }\nconsole.log(buildGreeting(''))\n"],"mappings":";AAA0B,SAAS,CAAa,CAAC,EAAsB,CAAE,GAAI,CAAC,EAAM,MAAU,MAAjF,cAA2F,EAAG,OAAO,EAClH,QAAQ,IAAI,EAAc,EAAE,CAAC","names":[]}"#;

    // A minified line `a();a();…` and a source line `<name>();` per name, with one token mapping each
    // `a` to the start of its original name, as Bun writes them.
    fn renaming_map(originals: &[String]) -> (String, String) {
        let minified = "a();".repeat(originals.len());
        let source: String = originals.iter().map(|name| format!("{name}();")).collect();
        let mut builder = SourceMapBuilder::new(None);
        let src = builder.add_source("src.js");
        builder.set_source_contents(src, Some(source.as_str()));
        let mut src_col = 0;
        for (index, name) in originals.iter().enumerate() {
            builder.add_raw(0, index as u32 * 4, 0, src_col, Some(src), None, false);
            src_col += name.encode_utf16().count() as u32 + 3;
        }
        let mut map = Vec::new();
        builder.into_sourcemap().to_writer(&mut map).unwrap();
        (minified, String::from_utf8(map).unwrap())
    }

    fn recovered_names(minified: &str, map: &str, count: usize) -> Vec<Option<String>> {
        let named = add_names_from_sources(minified, map).unwrap();
        let named = SourceMap::from_slice(named.as_bytes()).unwrap();
        (0..count)
            .map(|index| {
                let token = named.lookup_token(0, index as u32 * 4).unwrap();
                token.get_name().map(str::to_string)
            })
            .collect()
    }

    #[test]
    fn maps_that_already_have_names_are_left_alone() {
        let named = r#"{"version":3,"sources":["a.js"],"sourcesContent":["function longName() {}"],"names":["longName"],"mappings":"AAAA,SAASA"}"#;

        assert_eq!(add_names_from_sources("function a(){}", named), None);
    }

    #[test]
    fn original_columns_count_utf16_code_units() {
        let named = add_names_from_sources(BUN_MINIFIED, BUN_MAP).unwrap();
        let named = SourceMap::from_slice(named.as_bytes()).unwrap();
        let scope_name_token = named.lookup_token(1, 9).unwrap();
        assert_eq!(scope_name_token.get_name(), Some("buildGreeting"));
    }

    #[test]
    fn maps_with_range_mappings_are_left_alone() {
        // Marks the last of the 20 tokens on the second line as a range token.
        let with_range = BUN_MAP.replace(r#""names":[]"#, r#""names":[],"rangeMappings":";AAAC""#);

        assert_eq!(add_names_from_sources(BUN_MINIFIED, &with_range), None);
    }

    #[test]
    fn a_map_whose_source_root_outgrows_it_is_left_alone() {
        let root = "r".repeat(10_000);
        let sources: Vec<String> = std::iter::once("\"../src/index.ts\"".to_string())
            .chain((0..100).map(|index| format!("\"s{index}.ts\"")))
            .collect();
        let rooted = BUN_MAP.replace(
            r#""sources":["../src/index.ts"]"#,
            &format!(r#""sourceRoot":"{root}","sources":[{}]"#, sources.join(",")),
        );

        assert_eq!(add_names_from_sources(BUN_MINIFIED, &rooted), None);
    }

    #[test]
    fn indexing_past_the_scan_budget_leaves_the_map_alone() {
        // One token, so the budget is its 1 MiB floor. The UTF-16 index of a 2 MiB line with one
        // non-ASCII character overruns it, and so does the line index of 200,001 lines.
        for (case, source, src_line) in [
            (
                "long non-ASCII line",
                format!("longName({}é);", "x".repeat(2 * 1024 * 1024)),
                0,
            ),
            (
                "token past many lines",
                format!("{}longName();", "\n".repeat(200_000)),
                200_000,
            ),
        ] {
            let mut builder = SourceMapBuilder::new(None);
            let src = builder.add_source("src.js");
            builder.set_source_contents(src, Some(source.as_str()));
            builder.add_raw(0, 0, src_line, 0, Some(src), None, false);
            let mut map = Vec::new();
            builder.into_sourcemap().to_writer(&mut map).unwrap();

            assert_eq!(
                add_names_from_sources("a();", &String::from_utf8(map).unwrap()),
                None,
                "{case}"
            );
        }
    }

    #[test]
    fn names_keep_every_javascript_identifier_character() {
        let originals = ["cafe\u{301}".to_string(), "foo\u{200C}bar".to_string()];
        let (minified, map) = renaming_map(&originals);

        assert_eq!(
            recovered_names(&minified, &map, 2),
            originals.map(Some).to_vec()
        );
    }

    #[test]
    fn an_identifier_longer_than_the_cap_stays_unnamed() {
        let originals = ["short".to_string(), "x".repeat(300)];
        let (minified, map) = renaming_map(&originals);

        assert_eq!(
            recovered_names(&minified, &map, 2),
            [Some("short".to_string()), None]
        );
    }

    #[test]
    fn a_map_that_needs_more_scanning_than_its_budget_keeps_its_names_empty() {
        // 6,000 tokens scan about 1.2 MB of 200-byte names, past the 1 MiB floor of the budget.
        let originals: Vec<String> = (0..6000).map(|index| format!("n{index:0>199}")).collect();
        let (minified, map) = renaming_map(&originals);

        assert_eq!(add_names_from_sources(&minified, &map), None);
    }
}
