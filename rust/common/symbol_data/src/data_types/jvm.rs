use std::{collections::BTreeMap, ops::Range};

use crate::{
    error::Error,
    symbol_data::{decompress_zstd_limited, SymbolData, SymbolDataType},
    utils::assert_at_least_as_long_as,
};

/// Symbols for one JVM build: an optional ProGuard/R8 mapping and the build's source files.
///
/// `sources` maps a lookup key to the text of one source file. The key is the file's package
/// path joined with its file name (`com/acme/Foo.kt`), because a JVM stack frame carries only the
/// class name and the source file name, not the path of the file in the repository.
///
/// The encoding compresses the mapping and each source file on its own, and the container around
/// it stays uncompressed. A reader ([`IndexedJvmBundle`]) then keeps the compressed bytes and
/// decompresses only the file a stack frame points at, instead of every file of the build.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct JvmBundle {
    pub mapping: Option<String>,
    pub sources: BTreeMap<String, String>,
}

// Each source entry needs memory for its index entry, also when its key and contents are empty.
// The reader rejects a larger count before it builds the index, so that a small bundle cannot make
// the reader allocate much more memory than the bundle size suggests. One application has far
// fewer source files.
pub const MAX_JVM_BUNDLE_SOURCES: usize = 100_000;

/// The largest source file a reader decompresses. The CLI leaves out larger files, which are
/// almost always generated code that no stack frame points at.
pub const MAX_JVM_SOURCE_FILE_BYTES: usize = 1024 * 1024;

// Bumped when the payload layout changes, so that a reader rejects a layout it does not know
// instead of misreading it.
const FORMAT_VERSION: u8 = 1;
const ZSTD_LEVEL: i32 = 3;

impl JvmBundle {
    /// The mapping and sources as uncompressed bytes. They are the same for the same mapping and
    /// sources, also across zstd versions, which can compress the same text to different bytes.
    /// The CLI derives the symbol set id and content hash from them.
    pub fn canonical_bytes(&self) -> Vec<u8> {
        let mut buffer = Vec::new();
        match &self.mapping {
            Some(mapping) => {
                buffer.push(1);
                push_bytes(&mut buffer, mapping.as_bytes());
            }
            None => buffer.push(0),
        }
        buffer.extend_from_slice(&(self.sources.len() as u64).to_le_bytes());
        for (key, content) in &self.sources {
            push_bytes(&mut buffer, key.as_bytes());
            push_bytes(&mut buffer, content.as_bytes());
        }
        buffer
    }
}

/// A JVM bundle read for lookups. It holds the bundle's compressed bytes and an index of its
/// source files, and decompresses a file only when asked for it. Reading it decompresses nothing.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IndexedJvmBundle {
    data: Vec<u8>,
    mapping: Option<Range<usize>>,
    sources: Vec<(Range<usize>, Range<usize>)>,
    decompressed_size: usize,
}

impl IndexedJvmBundle {
    pub fn mapping(&self, max_bytes: usize) -> Result<Option<String>, Error> {
        self.mapping
            .clone()
            .map(|range| decompress_text(&self.data[range], max_bytes))
            .transpose()
    }

    pub fn source(&self, key: &str) -> Result<Option<String>, Error> {
        let Some(index) = self.source_index(key) else {
            return Ok(None);
        };
        let content = self.sources[index].1.clone();
        decompress_text(&self.data[content], MAX_JVM_SOURCE_FILE_BYTES).map(Some)
    }

    pub fn contains_source(&self, key: &str) -> bool {
        self.source_index(key).is_some()
    }

    fn source_index(&self, key: &str) -> Option<usize> {
        self.sources
            .binary_search_by(|(key_range, _)| self.data[key_range.clone()].cmp(key.as_bytes()))
            .ok()
    }

    pub fn source_count(&self) -> usize {
        self.sources.len()
    }

    pub fn byte_count(&self) -> usize {
        self.data.capacity()
            + self.sources.capacity() * std::mem::size_of::<(Range<usize>, Range<usize>)>()
    }
}

struct Reader<'a> {
    data: &'a [u8],
    offset: usize,
}

impl Reader<'_> {
    fn take(&mut self, len: usize) -> Result<Range<usize>, Error> {
        let end = self
            .offset
            .checked_add(len)
            .ok_or(Error::DataTooShort(u64::MAX, self.data.len() as u64))?;
        assert_at_least_as_long_as(end, self.data.len())?;
        let range = self.offset..end;
        self.offset = end;
        Ok(range)
    }

    fn u8(&mut self) -> Result<u8, Error> {
        let range = self.take(1)?;
        Ok(self.data[range.start])
    }

    fn u64(&mut self) -> Result<u64, Error> {
        let range = self.take(8)?;
        Ok(u64::from_le_bytes(self.data[range].try_into().unwrap()))
    }

    fn bytes(&mut self) -> Result<Range<usize>, Error> {
        let len = self.u64()?;
        let len = usize::try_from(len).map_err(|_| Error::DataTooShort(len, 0))?;
        self.take(len)
    }
}

fn push_bytes(buffer: &mut Vec<u8>, value: &[u8]) {
    buffer.extend_from_slice(&(value.len() as u64).to_le_bytes());
    buffer.extend_from_slice(value);
}

fn compress(text: &str) -> Result<Vec<u8>, Error> {
    zstd::bulk::compress(text.as_bytes(), ZSTD_LEVEL)
        .map_err(|e| Error::CompressionError(e.to_string()))
}

// A reader bounds its work by the size a part declares, so each part must be exactly one zstd
// frame that declares its size. Several frames, or one without a size, would make a reader scan or
// decompress more than the part's compressed bytes suggest.
fn declared_size(frame: &[u8]) -> Result<usize, Error> {
    let frame_len = zstd::zstd_safe::find_frame_compressed_size(frame).map_err(|code| {
        Error::CompressionError(zstd::zstd_safe::get_error_name(code).to_string())
    })?;
    if frame_len != frame.len() {
        return Err(Error::CompressionError(
            "a part holds more than one zstd frame".to_string(),
        ));
    }
    let size = zstd::zstd_safe::get_frame_content_size(frame)
        .map_err(|e| Error::CompressionError(e.to_string()))?
        .ok_or_else(|| Error::CompressionError("a part does not declare its size".to_string()))?;
    usize::try_from(size).map_err(|_| Error::DecompressedTooLarge(usize::MAX as u64))
}

/// The bytes a reader decompresses to parse the bundle in `payload`: the payload itself and its
/// mapping. Source files are decompressed later, one at a time. None when the mapping does not
/// declare its size.
pub(crate) fn parse_size(payload: &[u8]) -> Result<Option<usize>, Error> {
    let mut reader = Reader {
        data: payload,
        offset: 0,
    };
    let version = reader.u8()?;
    if version != FORMAT_VERSION {
        return Err(Error::WrongVersion(version.into(), FORMAT_VERSION.into()));
    }
    if reader.u8()? == 0 {
        return Ok(Some(payload.len()));
    }
    let mapping = reader.bytes()?;
    let declared = zstd::zstd_safe::get_frame_content_size(&payload[mapping])
        .map_err(|e| Error::CompressionError(e.to_string()))?;
    Ok(declared
        .and_then(|size| usize::try_from(size).ok())
        .and_then(|size| size.checked_add(payload.len())))
}

fn decompress_text(frame: &[u8], max_bytes: usize) -> Result<String, Error> {
    Ok(String::from_utf8(decompress_zstd_limited(
        frame, max_bytes,
    )?)?)
}

impl SymbolData for IndexedJvmBundle {
    fn from_bytes(data: Vec<u8>) -> Result<Self, Error> {
        let mut reader = Reader {
            data: &data,
            offset: 0,
        };

        let version = reader.u8()?;
        if version != FORMAT_VERSION {
            return Err(Error::WrongVersion(version.into(), FORMAT_VERSION.into()));
        }

        let mapping = match reader.u8()? {
            0 => None,
            _ => Some(reader.bytes()?),
        };
        let mut decompressed_size = match &mapping {
            Some(range) => declared_size(&data[range.clone()])?,
            None => 0,
        };

        let count = reader.u64()?;
        if count > MAX_JVM_BUNDLE_SOURCES as u64 {
            return Err(Error::TooManyEntries(count, MAX_JVM_BUNDLE_SOURCES as u64));
        }
        let mut sources: Vec<(Range<usize>, Range<usize>)> = Vec::with_capacity(count as usize);
        for _ in 0..count {
            let key = reader.bytes()?;
            std::str::from_utf8(&data[key.clone()])
                .map_err(|e| Error::InvalidUtf8(e.to_string()))?;
            // Lookups binary search the keys, so they must be in order and unique, as the writer
            // writes them.
            if let Some((previous, _)) = sources.last() {
                if data[previous.clone()] >= data[key.clone()] {
                    return Err(Error::UnsortedEntries);
                }
            }
            let content = reader.bytes()?;
            let size = declared_size(&data[content.clone()])?;
            if size > MAX_JVM_SOURCE_FILE_BYTES {
                return Err(Error::DecompressedTooLarge(
                    MAX_JVM_SOURCE_FILE_BYTES as u64,
                ));
            }
            decompressed_size = decompressed_size.saturating_add(size);
            sources.push((key, content));
        }

        if reader.offset != data.len() {
            return Err(Error::DataTooLong(data.len() as u64, reader.offset as u64));
        }

        Ok(Self {
            data,
            mapping,
            sources,
            decompressed_size,
        })
    }

    fn into_bytes(self) -> Result<Vec<u8>, Error> {
        Ok(self.data)
    }

    fn data_type() -> SymbolDataType {
        SymbolDataType::JvmBundle
    }

    fn compress_container() -> bool {
        false
    }
}

impl SymbolData for JvmBundle {
    fn from_bytes(data: Vec<u8>) -> Result<Self, Error> {
        Self::from_bytes_limited(data, usize::MAX)
    }

    // The container holds every part compressed, so its own limit only covers the compressed
    // bytes. The decompressed parts count against the limit as well.
    fn from_bytes_limited(data: Vec<u8>, max_bytes: usize) -> Result<Self, Error> {
        let indexed = IndexedJvmBundle::from_bytes(data)?;
        if indexed.decompressed_size > max_bytes {
            return Err(Error::DecompressedTooLarge(max_bytes as u64));
        }
        let mapping = indexed.mapping(max_bytes)?;
        let mut sources = BTreeMap::new();
        for (key, content) in &indexed.sources {
            let key = String::from_utf8(indexed.data[key.clone()].to_vec())?;
            let content =
                decompress_text(&indexed.data[content.clone()], MAX_JVM_SOURCE_FILE_BYTES)?;
            sources.insert(key, content);
        }
        Ok(Self { mapping, sources })
    }

    fn into_bytes(self) -> Result<Vec<u8>, Error> {
        let mut buffer = vec![FORMAT_VERSION];
        match &self.mapping {
            Some(mapping) => {
                buffer.push(1);
                push_bytes(&mut buffer, &compress(mapping)?);
            }
            None => buffer.push(0),
        }
        buffer.extend_from_slice(&(self.sources.len() as u64).to_le_bytes());
        for (key, content) in &self.sources {
            push_bytes(&mut buffer, key.as_bytes());
            push_bytes(&mut buffer, &compress(content)?);
        }
        Ok(buffer)
    }

    fn data_type() -> SymbolDataType {
        SymbolDataType::JvmBundle
    }

    fn compress_container() -> bool {
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bundle(sources: &[(&str, &str)]) -> JvmBundle {
        JvmBundle {
            mapping: None,
            sources: sources
                .iter()
                .map(|(key, content)| (key.to_string(), content.to_string()))
                .collect(),
        }
    }

    #[test]
    fn a_bundle_over_the_source_limit_is_rejected_before_its_entries_are_read() {
        let count = MAX_JVM_BUNDLE_SOURCES as u64 + 1;
        let mut data = vec![FORMAT_VERSION, 0];
        data.extend_from_slice(&count.to_le_bytes());

        assert_eq!(
            IndexedJvmBundle::from_bytes(data),
            Err(Error::TooManyEntries(count, MAX_JVM_BUNDLE_SOURCES as u64))
        );
    }

    #[test]
    fn an_indexed_bundle_finds_each_file_and_only_those() {
        let data = bundle(&[
            ("Root.java", "class Root {}"),
            ("com/acme/Empty.kt", ""),
            ("com/acme/Foo.kt", "package com.acme\n"),
        ])
        .into_bytes()
        .unwrap();
        let indexed = IndexedJvmBundle::from_bytes(data).unwrap();

        assert_eq!(indexed.source_count(), 3);
        assert_eq!(
            indexed.source("Root.java").unwrap().as_deref(),
            Some("class Root {}")
        );
        assert_eq!(
            indexed.source("com/acme/Empty.kt").unwrap().as_deref(),
            Some("")
        );
        assert_eq!(
            indexed.source("com/acme/Foo.kt").unwrap().as_deref(),
            Some("package com.acme\n")
        );
        assert_eq!(indexed.source("com/acme/Bar.kt").unwrap(), None);
        assert_eq!(indexed.source("").unwrap(), None);
    }

    #[test]
    fn an_indexed_bundle_holds_the_compressed_size_of_its_sources() {
        let text = "public class Foo { void bar() { System.out.println(42); } }\n".repeat(200);
        let sources: BTreeMap<String, String> = (0..100)
            .map(|i| (format!("com/acme/Foo{i}.java"), text.clone()))
            .collect();
        let text_bytes: usize = sources.values().map(String::len).sum();
        let data = JvmBundle {
            mapping: None,
            sources,
        }
        .into_bytes()
        .unwrap();
        let indexed = IndexedJvmBundle::from_bytes(data).unwrap();

        assert!(
            indexed.byte_count() * 10 < text_bytes,
            "{} bytes held for {text_bytes} bytes of text",
            indexed.byte_count()
        );
    }

    #[test]
    fn a_file_over_the_size_limit_is_rejected_before_it_is_decompressed() {
        let data = bundle(&[("Big.java", &"a".repeat(MAX_JVM_SOURCE_FILE_BYTES + 1))])
            .into_bytes()
            .unwrap();

        assert_eq!(
            IndexedJvmBundle::from_bytes(data),
            Err(Error::DecompressedTooLarge(
                MAX_JVM_SOURCE_FILE_BYTES as u64
            ))
        );
    }

    fn bundle_with_content(content: &[u8]) -> Vec<u8> {
        let mut data = vec![FORMAT_VERSION, 0];
        data.extend_from_slice(&1u64.to_le_bytes());
        push_bytes(&mut data, b"Foo.kt");
        push_bytes(&mut data, content);
        data
    }

    #[test]
    fn a_part_of_many_zstd_frames_is_rejected() {
        let mut frames = compress("class Foo").unwrap();
        for _ in 0..1000 {
            frames.extend(compress("").unwrap());
        }

        assert!(matches!(
            IndexedJvmBundle::from_bytes(bundle_with_content(&frames)),
            Err(Error::CompressionError(_))
        ));
    }

    #[test]
    fn a_part_that_does_not_declare_its_size_is_rejected() {
        use std::io::Write as _;
        let mut encoder = zstd::Encoder::new(Vec::new(), ZSTD_LEVEL).unwrap();
        encoder.write_all(b"class Foo").unwrap();
        let frame = encoder.finish().unwrap();
        assert!(matches!(
            zstd::zstd_safe::get_frame_content_size(&frame),
            Ok(None)
        ));

        assert!(matches!(
            IndexedJvmBundle::from_bytes(bundle_with_content(&frame)),
            Err(Error::CompressionError(_))
        ));
    }

    #[test]
    fn a_limited_full_read_counts_the_decompressed_sources() {
        let data = bundle(&[("Foo.java", &"a".repeat(100_000))])
            .into_bytes()
            .unwrap();
        assert!(data.len() < 1_000);

        assert_eq!(
            JvmBundle::from_bytes_limited(data.clone(), 50_000),
            Err(Error::DecompressedTooLarge(50_000))
        );
        assert!(JvmBundle::from_bytes_limited(data, 100_000).is_ok());
    }

    #[test]
    fn the_parse_size_counts_the_mapping_but_not_the_sources() {
        let with_mapping = JvmBundle {
            mapping: Some("b".repeat(1_000_000)),
            sources: [("Foo.java".to_string(), "a".repeat(1_000_000))].into(),
        }
        .into_bytes()
        .unwrap();

        let size = parse_size(&with_mapping).unwrap().unwrap();
        assert_eq!(size, 1_000_000 + with_mapping.len());
    }

    #[test]
    fn keys_out_of_order_are_rejected() {
        let mut data = vec![FORMAT_VERSION, 0];
        data.extend_from_slice(&2u64.to_le_bytes());
        for key in ["b.kt", "a.kt"] {
            push_bytes(&mut data, key.as_bytes());
            push_bytes(&mut data, &compress("").unwrap());
        }

        assert_eq!(
            IndexedJvmBundle::from_bytes(data),
            Err(Error::UnsortedEntries)
        );
    }

    #[test]
    fn an_unknown_layout_version_is_rejected() {
        let mut data = bundle(&[]).into_bytes().unwrap();
        data[0] = FORMAT_VERSION + 1;

        assert!(matches!(
            IndexedJvmBundle::from_bytes(data),
            Err(Error::WrongVersion(..))
        ));
    }

    #[test]
    fn canonical_bytes_do_not_depend_on_compression() {
        let a = bundle(&[("com/acme/Foo.kt", "package com.acme\n")]);
        let b = bundle(&[("com/acme/Foo.kt", "package com.acme\n")]);
        let c = bundle(&[("com/acme/Foo.kt", "package com.acme.other\n")]);

        assert_eq!(a.canonical_bytes(), b.canonical_bytes());
        assert_ne!(a.canonical_bytes(), c.canonical_bytes());
        assert!(a
            .canonical_bytes()
            .windows(b"package com.acme\n".len())
            .any(|w| w == b"package com.acme\n"));
    }
}
