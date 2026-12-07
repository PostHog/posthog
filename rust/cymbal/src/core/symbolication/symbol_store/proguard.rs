use std::{
    fmt::Display,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc, LazyLock,
    },
};

use async_trait::async_trait;
use bytes::Bytes;
use moka::future::Cache;
use posthog_symbol_data::{
    read_symbol_data_with_byte_count_limited, IndexedJvmBundle, ProguardMapping, SymbolDataError,
};
use tracing::warn;

use crate::{
    core::config::ResolverConfig,
    error::{ProguardError, ResolveError, UnhandledError},
    metric_consts::SYMBOL_SET_DECOMPRESSED_BYTES,
    symbolication::symbol_store::{
        caching::Countable, record_size_limit_exceeded, Fetcher, ParsePermit, Parser,
    },
};

/// A JVM symbol set: a ProGuard mapping, the build's source files, or both. A set uploaded by
/// `posthog-cli proguard upload` holds only a mapping. A set that hog bundles from source folders
/// holds the sources of an unobfuscated build and no mapping.
pub struct FetchedMapping {
    id: u64,
    cache_bytes: Option<Vec<u8>>,
    sources: Option<IndexedJvmBundle>,
}

// Decompressed source files of every cached JVM symbol set. The frames of one exception mostly
// point at a few files, so each file is decompressed once rather than once per frame.
const DECOMPRESSED_SOURCES_MAX_BYTES: u64 = 64 * 1024 * 1024;

// Each entry also costs memory outside its key and text: the allocations that hold them, and
// moka's hash table slot, order queue nodes and entry metadata. The charge over-counts that, so
// that a bundle of many empty files cannot hold more entries than the budget allows for.
const DECOMPRESSED_SOURCE_ENTRY_OVERHEAD_BYTES: usize = 512;

static DECOMPRESSED_SOURCES: LazyLock<Cache<(u64, String), Arc<str>>> = LazyLock::new(|| {
    Cache::builder()
        .max_capacity(DECOMPRESSED_SOURCES_MAX_BYTES)
        .weigher(|(_, key): &(u64, String), text: &Arc<str>| {
            u32::try_from(DECOMPRESSED_SOURCE_ENTRY_OVERHEAD_BYTES + key.len() + text.len())
                .unwrap_or(u32::MAX)
        })
        .build()
});

static NEXT_MAPPING_ID: AtomicU64 = AtomicU64::new(0);

fn next_mapping_id() -> u64 {
    NEXT_MAPPING_ID.fetch_add(1, Ordering::Relaxed)
}

impl Countable for FetchedMapping {
    fn byte_count(&self) -> usize {
        let cache = self.cache_bytes.as_ref().map_or(0, Vec::len);
        let sources = self
            .sources
            .as_ref()
            .map_or(0, IndexedJvmBundle::byte_count);
        std::mem::size_of::<Self>() + cache + sources
    }
}

pub struct ProguardProvider {
    max_decompressed_bytes: usize,
}

impl ProguardProvider {
    pub fn new(config: &ResolverConfig) -> Self {
        Self {
            max_decompressed_bytes: config.symbol_set_max_decompressed_bytes.get(),
        }
    }
}

// Enum it's impossible to construct, allowing us to type-brand an OrChunkID for proguard maps specifically.
// Chunk ID's aren't injected into proguard maps and java projects the way they are in e.g. JS projects,
// instead being derived from project metadata (name, version) available at both build and run time. The SDK tags
// each frame in a java exception with this derived chunk ID, and we use the normal chunk id layer etc to fetch
// it for us
#[derive(Debug, Clone)]
pub enum ProguardRef {}

#[async_trait]
impl Fetcher for ProguardProvider {
    type Ref = ProguardRef;
    type Fetched = Bytes;
    type Err = ResolveError;

    async fn fetch(&self, _: i32, _: ProguardRef) -> Result<Bytes, Self::Err> {
        unreachable!("ProguardRef is impossible to construct, so cannot be passed")
    }
}

#[async_trait]
impl Parser for ProguardProvider {
    type Source = Bytes;
    type Set = FetchedMapping;
    type Err = ResolveError;

    async fn parse(
        &self,
        source: Self::Source,
        permit: ParsePermit,
    ) -> Result<FetchedMapping, ResolveError> {
        // zstd decompress + ProguardCache::write are CPU-bound; offload from the tokio
        // runtime so a large mapping doesn't block other in-flight requests.
        let max_decompressed_bytes = self.max_decompressed_bytes;
        tokio::task::spawn_blocking(move || -> Result<FetchedMapping, ResolveError> {
            let _permit = permit;
            let mapping = read_symbol_data_with_byte_count_limited::<ProguardMapping>(
                &source,
                max_decompressed_bytes,
            );
            // A JVM symbol set is one of two container types under the same ref. The type tag
            // decides, so only a type mismatch falls through to the second type.
            if let Err(SymbolDataError::InvalidDataType(..)) = mapping {
                let (bundle, decompressed_bytes): (IndexedJvmBundle, usize) =
                    read_symbol_data_with_byte_count_limited(&source, max_decompressed_bytes)
                        .inspect_err(|e| record_size_limit_exceeded(e, "jvm", "container"))
                        .map_err(ProguardError::DataError)?;
                metrics::histogram!(SYMBOL_SET_DECOMPRESSED_BYTES, "kind" => "jvm")
                    .record(decompressed_bytes as f64);
                return Ok(FetchedMapping::from_bundle(bundle, max_decompressed_bytes)?);
            }
            let (map, decompressed_bytes) = mapping
                .inspect_err(|e| record_size_limit_exceeded(e, "proguard", "container"))
                .map_err(ProguardError::DataError)?;
            metrics::histogram!(SYMBOL_SET_DECOMPRESSED_BYTES, "kind" => "proguard")
                .record(decompressed_bytes as f64);
            Ok(FetchedMapping::new(map, decompressed_bytes)?)
        })
        .await
        .map_err(|e| UnhandledError::Other(format!("proguard parse task failed: {e}")))?
    }
}

fn build_cache(content: &str) -> Result<Vec<u8>, ProguardError> {
    let mapping = proguard::ProguardMapping::new(content.as_bytes());
    if !mapping.is_valid() {
        return Err(ProguardError::InvalidMapping);
    }

    let mut cache_bytes = Vec::new();
    proguard::ProguardCache::write(&mapping, &mut cache_bytes)
        .map_err(|_| ProguardError::InvalidMapping)?;
    // The writer grows the Vec by doubling, so capacity can be up to twice the length.
    // The cache counts `len()`, so drop the spare capacity to keep the count accurate.
    cache_bytes.shrink_to_fit();
    proguard::ProguardCache::parse(&cache_bytes).map_err(|_| ProguardError::InvalidMapping)?;
    Ok(cache_bytes)
}

impl FetchedMapping {
    pub fn new(inner: ProguardMapping, _decompressed_bytes: usize) -> Result<Self, ProguardError> {
        Ok(Self {
            id: next_mapping_id(),
            cache_bytes: Some(build_cache(&inner.content)?),
            sources: None,
        })
    }

    pub fn from_bundle(
        bundle: IndexedJvmBundle,
        max_mapping_bytes: usize,
    ) -> Result<Self, ProguardError> {
        let mapping = bundle
            .mapping(max_mapping_bytes)
            .inspect_err(|e| record_size_limit_exceeded(e, "jvm", "mapping"))
            .map_err(ProguardError::DataError)?;
        Ok(Self {
            id: next_mapping_id(),
            cache_bytes: mapping.as_deref().map(build_cache).transpose()?,
            sources: Some(bundle),
        })
    }

    pub fn has_sources(&self) -> bool {
        self.sources.is_some()
    }

    pub fn get_cache<'a>(&'a self) -> Result<Option<proguard::ProguardCache<'a>>, ProguardError> {
        self.cache_bytes
            .as_deref()
            .map(|bytes| {
                proguard::ProguardCache::parse(bytes).map_err(|_| ProguardError::InvalidMapping)
            })
            .transpose()
    }

    pub fn remap_class(&self, class: &str) -> Result<Option<String>, ProguardError> {
        match self.get_cache()? {
            // A set with sources holds a whole JVM build, so a class its mapping does not name,
            // such as a JDK exception, kept its name. A set with only a mapping keeps answering
            // None, so a mapping that does not match its Android build still counts as a missing
            // class.
            Some(cache) => Ok(cache
                .remap_class(class)
                .or(self.has_sources().then_some(class))
                .map(ToString::to_string)),
            // Without a mapping the build was not obfuscated, so every class keeps its name.
            None => Ok(Some(class.to_string())),
        }
    }

    /// The text of the source file under `key`. A file that fails to decompress counts as
    /// missing, so its frames resolve without source context.
    pub async fn source(self: &Arc<Self>, key: &str) -> Option<Arc<str>> {
        if !self.sources.as_ref()?.contains_source(key) {
            return None;
        }
        let mapping = Arc::clone(self);
        let owned_key = key.to_string();
        // Frames at different locations resolve at the same time, so callers that miss on the
        // same file wait for one decompression. Up to a megabyte of decompression is CPU work,
        // which stays off the async workers.
        DECOMPRESSED_SOURCES
            .optionally_get_with((self.id, key.to_string()), async move {
                tokio::task::spawn_blocking(move || mapping.decompress_source(&owned_key))
                    .await
                    .ok()
                    .flatten()
            })
            .await
    }

    fn decompress_source(&self, key: &str) -> Option<Arc<str>> {
        self.sources
            .as_ref()?
            .source(key)
            .inspect_err(|e| {
                record_size_limit_exceeded(e, "jvm", "source");
                warn!("Failed to read source file {key:?} from a JVM symbol set: {e}");
            })
            .ok()
            .flatten()
            .map(Arc::from)
    }
}

impl Display for ProguardRef {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "ProguardRef")
    }
}

#[cfg(test)]
mod tests {
    use posthog_symbol_data::{read_symbol_data_with_byte_count, write_symbol_data, JvmBundle};

    use super::*;

    const PROGUARD_MAP: &str =
        include_str!("../../../../tests/static/proguard/mapping_example.txt");

    #[test]
    fn fetched_mapping_uses_proguard_cache_for_lookups() {
        let source = write_symbol_data(ProguardMapping {
            content: PROGUARD_MAP.to_string(),
        })
        .unwrap();
        let (mapping, byte_count): (ProguardMapping, usize) =
            read_symbol_data_with_byte_count(&source).unwrap();
        let fetched = FetchedMapping::new(mapping, byte_count).unwrap();
        let bundle = write_symbol_data(JvmBundle {
            mapping: Some(PROGUARD_MAP.to_string()),
            sources: [(
                "com/posthog/android/sample/MainActivity.java".to_string(),
                "class MainActivity {}\n".to_string(),
            )]
            .into(),
        })
        .unwrap();
        let (bundle, _) = read_symbol_data_with_byte_count::<IndexedJvmBundle>(&bundle).unwrap();
        let bundled = FetchedMapping::from_bundle(bundle, usize::MAX).unwrap();

        for (set, jdk_class) in [
            (&fetched, None),
            (
                &bundled,
                Some("java.lang.IllegalStateException".to_string()),
            ),
        ] {
            assert_eq!(
                set.remap_class("a1.c").unwrap(),
                Some("com.posthog.android.sample.MyCustomException3".to_string())
            );
            assert_eq!(
                set.remap_class("java.lang.IllegalStateException").unwrap(),
                jdk_class
            );
        }

        let cache = fetched.get_cache().unwrap().unwrap();
        let frame = proguard::StackFrame::with_file("a1.d", "onClick", 14, "SourceFile");
        let remapped: Vec<_> = cache.remap_frame(&frame).collect();

        assert!(remapped.iter().any(|frame| {
            frame.class() == "com.posthog.android.sample.MyCustomException3"
                && frame.method() == "<init>"
        }));
    }

    #[tokio::test]
    async fn a_source_bundle_counts_its_compressed_size_against_the_cache_budget() {
        let text = "public class Foo { void bar() { System.out.println(42); } }\n".repeat(200);
        let sources: std::collections::BTreeMap<String, String> = (0..100)
            .map(|i| (format!("com/acme/Foo{i}.java"), text.clone()))
            .collect();
        let text_bytes: usize = sources.values().map(String::len).sum();
        let data = write_symbol_data(JvmBundle {
            mapping: None,
            sources,
        })
        .unwrap();
        let (bundle, _) = read_symbol_data_with_byte_count::<IndexedJvmBundle>(&data).unwrap();
        let fetched = Arc::new(FetchedMapping::from_bundle(bundle, usize::MAX).unwrap());

        assert!(fetched.byte_count() >= data.len() / 2);
        assert!(fetched.byte_count() * 10 < text_bytes);
        let (first, concurrent) = tokio::join!(
            fetched.source("com/acme/Foo7.java"),
            fetched.source("com/acme/Foo7.java")
        );
        let first = first.unwrap();
        assert_eq!(&*first, text);
        assert!(Arc::ptr_eq(&first, &concurrent.unwrap()));
        let later = fetched.source("com/acme/Foo7.java").await.unwrap();
        assert!(Arc::ptr_eq(&first, &later));
        assert_eq!(fetched.source("com/acme/Missing.java").await, None);
    }
}
