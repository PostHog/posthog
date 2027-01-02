use posthog_symbol_data::{
    read_symbol_data_with_byte_count_limited, write_symbol_data, JvmBundle, MAX_JVM_BUNDLE_SOURCES,
    MAX_JVM_SOURCE_FILE_BYTES,
};
use rayon::prelude::*;
use serde::Serialize;
use std::{collections::BTreeMap, fs, path::Path};
use uuid::Uuid;

use crate::{
    node,
    proguard::is_valid_mapping,
    sources::{read_named_file, read_source_file, REFUSED_NOT_A_FILE, REFUSED_TOO_LARGE},
    upload::{content_hash, Container},
};

pub const BUNDLE_EXTENSION: &str = "jvmbundle";

// Fixed namespace for the bundle id (UUIDv5). The same sources give the same id on every machine,
// in every build and in every release, so a re-upload is skipped instead of conflicting with the
// symbol set already stored under that id.
const BUNDLE_ID_NAMESPACE: Uuid = Uuid::from_u128(0x096b_bc25_8f67_4bc9_8edc_cb21_b94f_0169);

// Caps what reading a bundle file can expand to, so that a file hog did not write cannot exhaust
// memory.
const MAX_READ_BYTES: usize = 2 * 1024 * 1024 * 1024;

// `read` refuses a bundle that expands past MAX_READ_BYTES, so upload could not send a bundle of
// more source text than that.
const MAX_SOURCE_BYTES: u64 = MAX_READ_BYTES as u64;

// Cymbal refuses a mapping that decompresses past SYMBOL_SET_MAX_DECOMPRESSED_BYTES, 512 MiB by
// default, so a larger mapping would upload and then fail every frame that uses the bundle.
const MAX_MAPPING_BYTES: u64 = 512 * 1024 * 1024;

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
pub enum InvalidMapping {
    NotUtf8,
    NotAMapping,
    TooLarge,
}

#[derive(Serialize)]
pub struct Skipped {
    path: String,
    reason: String,
}

#[derive(Serialize)]
pub struct Conflict {
    key: String,
    paths: Vec<String>,
}

#[derive(Serialize)]
pub struct BundleFile {
    id: String,
    #[serde(flatten)]
    container: Container,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Bundled {
    skipped: Vec<Skipped>,
    conflicts: Vec<Conflict>,
    file_count: usize,
    max_files: usize,
    source_bytes: u64,
    max_source_bytes: u64,
    max_mapping_bytes: u64,
    invalid_mapping: Option<InvalidMapping>,
    bundle: Option<BundleFile>,
}

#[derive(Serialize)]
#[serde(untagged)]
pub enum Read {
    Invalid {
        invalid: String,
    },
    #[serde(rename_all = "camelCase")]
    Bundle {
        id: String,
        content_hash: String,
        size: usize,
    },
}

enum Source {
    Read { key: String, content: String },
    Skipped(String),
}

fn read_source(path: &Path) -> Source {
    let content = match read_source_file(path, MAX_JVM_SOURCE_FILE_BYTES as u64) {
        // A file in a legacy encoding, such as Latin-1, still shows its code, with replacement
        // characters only where a byte is not valid UTF-8.
        Ok(bytes) => String::from_utf8(bytes)
            .unwrap_or_else(|error| String::from_utf8_lossy(error.as_bytes()).into_owned()),
        Err(reason) => return Source::Skipped(reason),
    };
    // Each byte that is not valid UTF-8 becomes a three-byte replacement character, so the text
    // can be larger than the file. A reader refuses the whole bundle when one source is over the
    // limit, so the file is left out instead.
    if content.len() > MAX_JVM_SOURCE_FILE_BYTES {
        return Source::Skipped(REFUSED_TOO_LARGE.to_string());
    }
    let file_name = path
        .file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_default();
    let nested_comments = path.extension().is_some_and(|extension| extension == "kt");
    let key = match package_name(&content, nested_comments) {
        Some(package) => format!("{}/{file_name}", package.replace('.', "/")),
        None => file_name,
    };
    Source::Read { key, content }
}

/// The id comes from the bundle bytes alone, which hold only the lookup keys, the file contents
/// and the mapping, never a local path, so a checkout in any folder gives the same id.
pub fn bundle(
    files: &[String],
    mapping: Option<&Path>,
    output: Option<&Path>,
) -> Result<Bundled, String> {
    bundle_within(
        files,
        mapping,
        output,
        MAX_JVM_BUNDLE_SOURCES,
        MAX_SOURCE_BYTES,
        MAX_MAPPING_BYTES,
    )
}

/// The text of a ProGuard or R8 mapping, unchanged, as `proguard upload` sends it.
fn read_mapping(path: &Path, limit: u64) -> Result<Result<String, InvalidMapping>, String> {
    let bytes = match read_named_file(path, limit) {
        Ok(bytes) => bytes,
        Err(reason) if reason == REFUSED_TOO_LARGE => return Ok(Err(InvalidMapping::TooLarge)),
        Err(reason) if reason == REFUSED_NOT_A_FILE => {
            return Err(format!("{reason}, open '{}'", path.display()))
        }
        Err(message) => return Err(message),
    };
    let Ok(content) = String::from_utf8(bytes) else {
        return Ok(Err(InvalidMapping::NotUtf8));
    };
    if !is_valid_mapping(content.as_bytes()) {
        return Ok(Err(InvalidMapping::NotAMapping));
    }
    Ok(Ok(content))
}

fn bundle_within(
    files: &[String],
    mapping: Option<&Path>,
    output: Option<&Path>,
    max_files: usize,
    max_source_bytes: u64,
    max_mapping_bytes: u64,
) -> Result<Bundled, String> {
    let mapping = match mapping
        .map(|path| read_mapping(path, max_mapping_bytes))
        .transpose()?
    {
        Some(Err(invalid)) => {
            return Ok(Bundled {
                skipped: Vec::new(),
                conflicts: Vec::new(),
                file_count: files.len(),
                max_files,
                source_bytes: 0,
                max_source_bytes,
                max_mapping_bytes,
                invalid_mapping: Some(invalid),
                bundle: None,
            })
        }
        Some(Ok(content)) => Some(content),
        None => None,
    };
    // A reader counts the mapping and the sources against one limit.
    let max_source_bytes =
        max_source_bytes.saturating_sub(mapping.as_ref().map_or(0, |content| content.len() as u64));
    // A file larger than one source can be is skipped when it is read, so its size does not count.
    let source_bytes: u64 = files
        .par_iter()
        .filter_map(|path| fs::metadata(path).ok())
        .map(|metadata| metadata.len())
        .filter(|&len| len <= MAX_JVM_SOURCE_FILE_BYTES as u64)
        .sum();
    if files.len() > max_files || source_bytes > max_source_bytes {
        return Ok(Bundled {
            skipped: Vec::new(),
            conflicts: Vec::new(),
            file_count: files.len(),
            max_files,
            source_bytes,
            max_source_bytes,
            max_mapping_bytes,
            invalid_mapping: None,
            bundle: None,
        });
    }

    let read: Vec<Source> = files
        .par_iter()
        .map(|path| read_source(Path::new(path)))
        .collect();

    let mut skipped = Vec::new();
    let mut candidates: BTreeMap<String, Vec<(&String, String)>> = BTreeMap::new();
    for (path, source) in files.iter().zip(read) {
        match source {
            Source::Read { key, content } => {
                candidates.entry(key).or_default().push((path, content))
            }
            Source::Skipped(reason) => skipped.push(Skipped {
                path: path.clone(),
                reason,
            }),
        }
    }

    let mut conflicts = Vec::new();
    let mut sources = BTreeMap::new();
    for (key, mut found) in candidates {
        if found.iter().any(|(_, content)| *content != found[0].1) {
            // A stack frame names only the package and the file, so PostHog cannot tell these
            // files apart. Showing no code is better than showing the code of the wrong file.
            conflicts.push(Conflict {
                key,
                paths: found.iter().map(|(path, _)| (*path).clone()).collect(),
            });
            continue;
        }
        sources.insert(key, found.swap_remove(0).1);
    }

    let file_count = sources.len();
    let bundle = if file_count == 0 {
        None
    } else {
        Some(write(sources, mapping, output)?)
    };
    Ok(Bundled {
        skipped,
        conflicts,
        file_count,
        max_files,
        source_bytes,
        max_source_bytes,
        max_mapping_bytes,
        invalid_mapping: None,
        bundle,
    })
}

fn bundle_id(canonical: &[u8]) -> String {
    Uuid::new_v5(&BUNDLE_ID_NAMESPACE, canonical).to_string()
}

fn write(
    sources: BTreeMap<String, String>,
    mapping: Option<String>,
    output: Option<&Path>,
) -> Result<BundleFile, String> {
    let bundle = JvmBundle { mapping, sources };
    // Compressed bytes can differ between zstd versions, so the id and the server's
    // identical-content check use the uncompressed bytes, which stay stable across hog releases.
    let canonical = bundle.canonical_bytes();
    let id = bundle_id(&canonical);
    let content_hash = content_hash([&canonical]);
    let bytes = write_symbol_data(bundle).map_err(|error| error.to_string())?;
    let container = Container::write_as(
        &bytes,
        output,
        &format!("{id}.{BUNDLE_EXTENSION}"),
        content_hash,
    )
    .map_err(|error| error.to_string())?;
    Ok(BundleFile { id, container })
}

/// The id and content hash come from what the bundle holds, not from its file name, so a renamed
/// file can't upload under another bundle's id.
pub fn read(path: &Path) -> Result<Read, String> {
    let bytes = node::read(path)?;
    let bundle = match read_symbol_data_with_byte_count_limited::<JvmBundle>(&bytes, MAX_READ_BYTES)
    {
        Ok((bundle, _)) => bundle,
        Err(error) => {
            return Ok(Read::Invalid {
                invalid: error.to_string(),
            })
        }
    };
    let canonical = bundle.canonical_bytes();
    Ok(Read::Bundle {
        id: bundle_id(&canonical),
        content_hash: content_hash([&canonical]),
        size: bytes.len(),
    })
}

/// The package a Java or Kotlin file declares, or `None` for the default package. Comments and
/// file annotations (`@file:JvmName("Utils")`) may come before the declaration, and comments and
/// line breaks may come between its names. Kotlin block comments nest and Java block comments do
/// not, so `nested_comments` is true only for a Kotlin file.
pub fn package_name(source: &str, nested_comments: bool) -> Option<String> {
    let mut rest = source.trim_start_matches('\u{feff}');
    loop {
        rest = skip_comments(rest, nested_comments);
        if !rest.starts_with('@') {
            break;
        }
        rest = skip_annotation(rest);
    }

    let mut rest = rest.strip_prefix("package")?;
    if !rest.starts_with(|c: char| c.is_whitespace() || c == '/') {
        return None;
    }
    let mut names = Vec::new();
    loop {
        let (name, after) = identifier(skip_comments(rest, nested_comments))?;
        names.push(name);
        match skip_comments(after, nested_comments).strip_prefix('.') {
            Some(after_dot) => rest = after_dot,
            None => return Some(names.join(".")),
        }
    }
}

fn skip_comments(mut source: &str, nested: bool) -> &str {
    loop {
        source = source.trim_start();
        if let Some(after) = source.strip_prefix("//") {
            source = after.split_once('\n').map_or("", |(_, next)| next);
        } else if let Some(after) = source.strip_prefix("/*") {
            source = skip_block_comment(after, nested);
        } else {
            return source;
        }
    }
}

fn skip_block_comment(source: &str, nested: bool) -> &str {
    let bytes = source.as_bytes();
    let mut depth = 1usize;
    let mut index = 0;
    while index + 1 < bytes.len() {
        match (bytes[index], bytes[index + 1]) {
            (b'*', b'/') => {
                depth -= 1;
                index += 2;
                if depth == 0 {
                    return &source[index..];
                }
            }
            (b'/', b'*') if nested => {
                depth += 1;
                index += 2;
            }
            _ => index += 1,
        }
    }
    ""
}

fn identifier(source: &str) -> Option<(&str, &str)> {
    let quoted = source.strip_prefix('`');
    let unquoted = quoted.unwrap_or(source);
    let end = unquoted
        .find(|c: char| !(c.is_alphanumeric() || c == '_' || c == '$'))
        .unwrap_or(unquoted.len());
    let (name, mut after) = unquoted.split_at(end);
    if quoted.is_some() {
        after = after.strip_prefix('`')?;
    }
    (!name.is_empty()).then_some((name, after))
}

fn skip_annotation(source: &str) -> &str {
    let after_at = &source[1..];
    let name_end = after_at
        .find(|c: char| !(c.is_alphanumeric() || matches!(c, '_' | '.' | ':')))
        .unwrap_or(after_at.len());
    let after_name = &after_at[name_end..];
    match after_name.trim_start().chars().next() {
        Some(open @ ('(' | '[')) => skip_balanced(after_name.trim_start(), open),
        _ => after_name,
    }
}

// Skips one bracketed group, such as an annotation's arguments. Brackets inside string literals
// do not count, so `@file:Suppress("a)b")` ends at the real closing bracket.
fn skip_balanced(source: &str, open: char) -> &str {
    let close = if open == '(' { ')' } else { ']' };
    let mut depth = 0usize;
    let mut in_string = false;
    let mut escaped = false;
    for (index, c) in source.char_indices() {
        if in_string {
            match c {
                _ if escaped => escaped = false,
                '\\' => escaped = true,
                '"' => in_string = false,
                _ => {}
            }
            continue;
        }
        match c {
            '"' => in_string = true,
            c if c == open => depth += 1,
            c if c == close => {
                depth -= 1;
                if depth == 0 {
                    return &source[index + c.len_utf8()..];
                }
            }
            _ => {}
        }
    }
    ""
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, path::PathBuf};

    fn scratch() -> PathBuf {
        let folder = std::env::temp_dir().join(format!("hog-worker-jvm-{}", Uuid::new_v4()));
        fs::create_dir(&folder).expect("the scratch folder is created");
        folder
    }

    #[test]
    fn package_name_reads_the_declaration() {
        let cases = [
            ("package com.acme;\n\nclass Foo {}", Some("com.acme")),
            ("package com.acme.billing\n\nimport java.util.List", Some("com.acme.billing")),
            (
                "/*\n * Copyright (c) Acme. package com.wrong;\n */\n// package com.wrong\npackage com.acme;",
                Some("com.acme"),
            ),
            ("\u{feff}package com.acme;", Some("com.acme")),
            ("@file:JvmName(\"Utils\")\n\npackage com.acme.util", Some("com.acme.util")),
            ("@file:Suppress(\"a)b\", \"c\")\npackage com.acme", Some("com.acme")),
            ("@Deprecated\npackage com.acme.old;", Some("com.acme.old")),
            ("package com.acme // the billing package\n", Some("com.acme")),
            ("package com.acme.`fun`\n", Some("com.acme.fun")),
            (
                "package com.acme /* the billing package */ .billing;",
                Some("com.acme.billing"),
            ),
            ("package com.acme\n    .billing;", Some("com.acme.billing")),
            ("package com.acme.$internal;", Some("com.acme.$internal")),
            ("import java.util.List;\n\nclass Foo {}", None),
            ("class packaged {}", None),
            ("", None),
        ];
        for (source, expected) in cases {
            for nested_comments in [false, true] {
                assert_eq!(
                    package_name(source, nested_comments).as_deref(),
                    expected,
                    "{source:?}"
                );
            }
        }

        let block_comments = [
            (
                "/* a /* b */ c */\npackage com.acme",
                true,
                Some("com.acme"),
            ),
            ("/* a /* b */\npackage com.acme;", false, Some("com.acme")),
        ];
        for (source, nested_comments, expected) in block_comments {
            assert_eq!(
                package_name(source, nested_comments).as_deref(),
                expected,
                "{source:?}"
            );
        }
    }

    fn write_file(root: &Path, relative: &str, content: &str) -> String {
        let path = root.join(relative);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, content).unwrap();
        path.to_string_lossy().into_owned()
    }

    #[test]
    fn sources_are_keyed_by_package_and_ambiguous_keys_are_dropped() {
        let root = &scratch();
        let files = [
            // Kotlin does not require the folder to match the package.
            write_file(
                root,
                "app/src/main/kotlin/billing/Invoice.kt",
                "package com.acme.billing\n",
            ),
            write_file(
                root,
                "a/com/acme/Clash.java",
                "package com.acme;\nclass Clash { int a; }\n",
            ),
            write_file(
                root,
                "b/com/acme/Clash.java",
                "package com.acme;\nclass Clash { int b; }\n",
            ),
            write_file(
                root,
                "a/com/acme/Same.java",
                "package com.acme;\nclass Same {}\n",
            ),
            write_file(
                root,
                "b/com/acme/Same.java",
                "package com.acme;\nclass Same {}\n",
            ),
            write_file(root, "Default.java", "class Default {}\n"),
        ];

        let bundled = bundle(&files, None, None).unwrap();

        assert_eq!(bundled.file_count, 3);
        assert_eq!(bundled.conflicts.len(), 1);
        assert_eq!(bundled.conflicts[0].key, "com/acme/Clash.java");
        assert_eq!(bundled.conflicts[0].paths, files[1..3]);
    }

    #[test]
    fn files_over_the_size_limit_are_skipped_and_a_file_that_is_not_utf8_is_kept() {
        let root = &scratch();
        let large = write_file(
            root,
            "Large.java",
            &"a".repeat(MAX_JVM_SOURCE_FILE_BYTES + 1),
        );
        let latin1 = root.join("Cafe.java");
        fs::write(&latin1, b"class Caf\xe9 {}\n").unwrap();
        let expands = root.join("Expands.java");
        fs::write(&expands, vec![0xe9; MAX_JVM_SOURCE_FILE_BYTES / 2]).unwrap();
        let kept = write_file(root, "Kept.java", "class Kept {}\n");

        let output = scratch();
        let bundled = bundle(
            &[
                large,
                latin1.to_string_lossy().into_owned(),
                expands.to_string_lossy().into_owned(),
                kept,
            ],
            None,
            Some(&output),
        )
        .unwrap();

        assert_eq!(bundled.file_count, 2);
        let written = fs::read(bundled.bundle.unwrap().container.path.unwrap()).unwrap();
        let sources = posthog_symbol_data::read_symbol_data::<JvmBundle>(&written)
            .unwrap()
            .sources;
        assert_eq!(sources["Cafe.java"], "class Caf\u{fffd} {}\n");
        let reasons: Vec<&str> = bundled
            .skipped
            .iter()
            .map(|skip| skip.reason.as_str())
            .collect();
        assert_eq!(reasons, ["exceeds the source file size limit"; 2]);
    }

    #[test]
    fn a_source_tree_over_a_limit_writes_no_bundle() {
        let root = &scratch();
        let files = [
            write_file(root, "Foo.java", "package com.acme;\nclass Foo {}\n"),
            write_file(root, "Bar.java", "package com.acme;\nclass Bar {}\n"),
        ];
        let source_bytes: u64 = files
            .iter()
            .map(|file| fs::metadata(file).unwrap().len())
            .sum();
        let mapping = "com.acme.Foo -> a.a:\n    8:8:int total() -> a\n";
        let mapping_path = write_file(root, "mapping.txt", mapping);
        let output = scratch();

        for (max_files, max_source_bytes, mapping) in [
            (1, u64::MAX, None),
            (usize::MAX, source_bytes - 1, None),
            (
                usize::MAX,
                source_bytes + mapping.len() as u64 - 1,
                Some(Path::new(&mapping_path)),
            ),
        ] {
            let bundled = bundle_within(
                &files,
                mapping,
                Some(&output),
                max_files,
                max_source_bytes,
                MAX_MAPPING_BYTES,
            )
            .unwrap();

            assert!(bundled.bundle.is_none());
            assert_eq!(
                (bundled.file_count, bundled.source_bytes),
                (2, source_bytes)
            );
        }
        assert_eq!(fs::read_dir(&output).unwrap().count(), 0);
    }

    #[test]
    fn a_written_bundle_reads_back_with_the_id_and_hash_it_was_written_with() {
        let output = scratch();
        let ids: Vec<String> = [scratch(), scratch()]
            .iter()
            .map(|checkout| {
                let file = write_file(
                    checkout,
                    "src/Foo.java",
                    "package com.acme;\nclass Foo {}\n",
                );
                bundle(&[file], None, Some(&output))
                    .unwrap()
                    .bundle
                    .unwrap()
                    .id
            })
            .collect();
        assert_eq!(
            ids[0], ids[1],
            "the id must not depend on the checkout folder"
        );

        let written = bundle(
            &[write_file(
                &output,
                "Foo.java",
                "package com.acme;\nclass Foo {}\n",
            )],
            None,
            Some(&output),
        )
        .unwrap()
        .bundle
        .unwrap();
        let Read::Bundle {
            id, content_hash, ..
        } = read(Path::new(written.container.path.as_deref().unwrap())).unwrap()
        else {
            panic!("the bundle must read back");
        };
        assert_eq!(
            (id, content_hash),
            (written.id, written.container.content_hash)
        );
    }

    #[test]
    fn a_mapping_goes_into_the_bundle_and_into_its_id() {
        let root = &scratch();
        let output = scratch();
        let sources = [write_file(
            root,
            "src/Checkout.java",
            "package com.acme;\nclass Checkout {}\n",
        )];
        let mapping = "com.acme.Checkout -> a.a:\n    8:8:int total() -> a\n";
        let mapping_path = write_file(root, "mapping.txt", mapping);

        let plain = bundle(&sources, None, Some(&output))
            .unwrap()
            .bundle
            .unwrap();
        let mapped = bundle(&sources, Some(Path::new(&mapping_path)), Some(&output))
            .unwrap()
            .bundle
            .unwrap();

        assert_ne!(plain.id, mapped.id);
        let path = mapped.container.path.as_deref().unwrap();
        let written =
            posthog_symbol_data::read_symbol_data::<JvmBundle>(&fs::read(path).unwrap()).unwrap();
        assert_eq!(written.mapping.as_deref(), Some(mapping));
        let Read::Bundle { id, .. } = read(Path::new(path)).unwrap() else {
            panic!("the bundle must read back");
        };
        assert_eq!(id, mapped.id);

        #[cfg(unix)]
        {
            let link = root.join("mapping-link.txt");
            std::os::unix::fs::symlink(&mapping_path, &link).unwrap();
            let linked = bundle(&sources, Some(&link), Some(&output)).unwrap();
            assert_eq!(linked.bundle.unwrap().id, mapped.id);
        }
    }

    #[test]
    fn a_mapping_hog_refuses_writes_no_bundle() {
        let root = &scratch();
        let output = scratch();
        let sources = [write_file(
            root,
            "Checkout.java",
            "package com.acme;\nclass Checkout {}\n",
        )];
        let notes = write_file(root, "notes.txt", "not a mapping\n");
        let latin1 = root.join("latin1.txt");
        fs::write(&latin1, b"com.acme.Caf\xe9 -> a.a:\n    int a -> a\n").unwrap();
        let mapping = "com.acme.Checkout -> a.a:\n    8:8:int total() -> a\n";
        let large = write_file(root, "mapping.txt", mapping);

        for (path, max_mapping_bytes, expected) in [
            (Path::new(&notes), MAX_MAPPING_BYTES, "not_a_mapping"),
            (latin1.as_path(), MAX_MAPPING_BYTES, "not_utf8"),
            (Path::new(&large), mapping.len() as u64 - 1, "too_large"),
        ] {
            let bundled = bundle_within(
                &sources,
                Some(path),
                Some(&output),
                MAX_JVM_BUNDLE_SOURCES,
                MAX_SOURCE_BYTES,
                max_mapping_bytes,
            )
            .unwrap();

            assert!(bundled.bundle.is_none());
            assert_eq!(
                serde_json::to_value(&bundled.invalid_mapping).unwrap(),
                expected
            );
        }
        assert_eq!(fs::read_dir(&output).unwrap().count(), 0);
    }

    #[test]
    fn a_file_that_is_not_a_bundle_is_invalid() {
        let path = write_file(&scratch(), "notes.jvmbundle", "not a bundle");

        assert!(matches!(
            read(Path::new(&path)).unwrap(),
            Read::Invalid { .. }
        ));
    }
}
