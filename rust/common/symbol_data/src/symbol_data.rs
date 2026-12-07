use std::io::{Read as _, Write as _};

use crate::{error::Error, utils::assert_at_least_as_long_as};

const MAGIC: &[u8] = b"posthog_error_tracking";
const VERSION: u32 = 2;
const V1_VERSION: u32 = 1;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SymbolDataType {
    SourceAndMap = 2,
    HermesMap = 3,
    ProguardMapping = 4,
    AppleDsym = 5,
    ElfDebugInfo = 6,
    JvmBundle = 7,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum Compression {
    None = 0,
    Zstd = 1,
}

impl TryFrom<u8> for Compression {
    type Error = Error;

    fn try_from(value: u8) -> Result<Self, Self::Error> {
        match value {
            0 => Ok(Compression::None),
            1 => Ok(Compression::Zstd),
            other => Err(Error::UnknownCompression(other)),
        }
    }
}

pub trait SymbolData: Sized {
    fn from_bytes(data: Vec<u8>) -> Result<Self, Error>;
    fn into_bytes(self) -> Result<Vec<u8>, Error>;

    /// Like `from_bytes`, for a type whose payload expands further when it is read. It fails with
    /// `Error::DecompressedTooLarge` rather than produce more than `max_bytes` in total.
    fn from_bytes_limited(data: Vec<u8>, _max_bytes: usize) -> Result<Self, Error> {
        Self::from_bytes(data)
    }
    fn data_type() -> SymbolDataType;

    /// Whether `write` compresses the payload. A type that compresses its parts itself turns it
    /// off, so that a reader can decompress one part without the others.
    fn compress_container() -> bool {
        true
    }
}

pub fn write<T>(data: T) -> Result<Vec<u8>, Error>
where
    T: SymbolData,
{
    let compression = if T::compress_container() {
        Compression::Zstd
    } else {
        Compression::None
    };
    write_inner(data, compression)
}

pub fn write_uncompressed<T>(data: T) -> Result<Vec<u8>, Error>
where
    T: SymbolData,
{
    write_inner(data, Compression::None)
}

fn write_inner<T>(data: T, compression: Compression) -> Result<Vec<u8>, Error>
where
    T: SymbolData,
{
    let d_type = T::data_type();
    let raw_bytes = data.into_bytes()?;

    let payload = match compression {
        Compression::None => raw_bytes,
        Compression::Zstd => {
            let mut encoder = zstd::Encoder::new(Vec::new(), 3)
                .map_err(|e| Error::CompressionError(e.to_string()))?;
            encoder
                .set_pledged_src_size(Some(raw_bytes.len() as u64))
                .map_err(|e| Error::CompressionError(e.to_string()))?;
            encoder
                .write_all(&raw_bytes)
                .map_err(|e| Error::CompressionError(e.to_string()))?;
            encoder
                .finish()
                .map_err(|e| Error::CompressionError(e.to_string()))?
        }
    };

    let mut buffer = Vec::with_capacity(v2_header_len() + payload.len());
    buffer.extend_from_slice(MAGIC);
    buffer.extend_from_slice(&VERSION.to_le_bytes());
    buffer.extend_from_slice(&(d_type as u32).to_le_bytes());
    buffer.push(compression as u8);
    buffer.extend_from_slice(&payload);
    Ok(buffer)
}

pub fn read_as<T>(data: &[u8]) -> Result<T, Error>
where
    T: SymbolData,
{
    read_as_with_byte_count(data).map(|(v, _)| v)
}

pub fn known_decompressed_size(data: &[u8]) -> Result<Option<usize>, Error> {
    let version = read_version(data)?;

    match version {
        V1_VERSION => {
            assert_at_least_as_long_as(v1_header_len(), data.len())?;
            assert_container_holds_parts_as_written(data, version, Compression::None)?;
            Ok(Some(data.len() - v1_header_len()))
        }
        VERSION => {
            assert_at_least_as_long_as(v2_header_len(), data.len())?;
            let compression = Compression::try_from(data[v2_header_len() - 1])?;
            assert_container_holds_parts_as_written(data, version, compression)?;
            let payload = &data[v2_header_len()..];
            match compression {
                // A reader decompresses a JVM bundle's mapping while it parses.
                Compression::None if is_data_type(data, SymbolDataType::JvmBundle) => {
                    crate::data_types::jvm::parse_size(payload)
                }
                Compression::None => Ok(Some(payload.len())),
                Compression::Zstd => known_zstd_decompressed_size(payload),
            }
        }
        other => Err(Error::WrongVersion(other, VERSION)),
    }
}

fn known_zstd_decompressed_size(mut data: &[u8]) -> Result<Option<usize>, Error> {
    let mut total = 0usize;
    while !data.is_empty() {
        let frame_len = zstd::zstd_safe::find_frame_compressed_size(data).map_err(|code| {
            Error::CompressionError(zstd::zstd_safe::get_error_name(code).to_string())
        })?;
        let Some(frame_size) = zstd::zstd_safe::get_frame_content_size(data)
            .map_err(|e| Error::CompressionError(e.to_string()))?
        else {
            return Ok(None);
        };
        let Ok(frame_size) = usize::try_from(frame_size) else {
            return Ok(None);
        };
        let Some(next_total) = total.checked_add(frame_size) else {
            return Ok(None);
        };
        total = next_total;
        data = &data[frame_len..];
    }
    Ok(Some(total))
}

/// Like `read_as`, but also returns the decompressed payload byte count.
/// This is useful for cache memory accounting when the container uses compression,
/// since the compressed size can be much smaller than the actual data in memory.
pub fn read_as_with_byte_count<T>(data: &[u8]) -> Result<(T, usize), Error>
where
    T: SymbolData,
{
    read_as_with_byte_count_limited(data, usize::MAX)
}

/// Like `read_as_with_byte_count`, but fails with `Error::DecompressedTooLarge` rather than
/// produce a payload larger than `max_bytes`. Use it for data from an untrusted source.
pub fn read_as_with_byte_count_limited<T>(
    data: &[u8],
    max_bytes: usize,
) -> Result<(T, usize), Error>
where
    T: SymbolData,
{
    let version = read_version(data)?;

    match version {
        V1_VERSION => {
            assert_at_least_as_long_as(v1_header_len(), data.len())?;
            assert_data_type_impl(data, T::data_type())?;
            assert_container_holds_parts_as_written(data, version, Compression::None)?;
            let payload = &data[v1_header_len()..];
            assert_within_limit(payload.len(), max_bytes)?;
            T::from_bytes_limited(payload.to_vec(), max_bytes).map(|v| (v, payload.len()))
        }
        VERSION => {
            assert_at_least_as_long_as(v2_header_len(), data.len())?;
            assert_data_type_impl(data, T::data_type())?;
            let compression = Compression::try_from(data[v2_header_len() - 1])?;
            assert_container_holds_parts_as_written(data, version, compression)?;
            let payload = &data[v2_header_len()..];
            let decompressed = match compression {
                Compression::None => {
                    assert_within_limit(payload.len(), max_bytes)?;
                    payload.to_vec()
                }
                Compression::Zstd => decompress_zstd_limited(payload, max_bytes)?,
            };
            let byte_count = decompressed.len();
            T::from_bytes_limited(decompressed, max_bytes).map(|v| (v, byte_count))
        }
        other => Err(Error::WrongVersion(other, VERSION)),
    }
}

pub(crate) fn decompress_zstd_limited(data: &[u8], max_bytes: usize) -> Result<Vec<u8>, Error> {
    // zstd fails a frame whose content differs from its declared size, so that size is safe to
    // reject on. A frame can omit it, so the read keeps a cap.
    if let Ok(Some(declared)) = known_zstd_decompressed_size(data) {
        assert_within_limit(declared, max_bytes)?;
    }
    let decoder =
        zstd::Decoder::with_buffer(data).map_err(|e| Error::CompressionError(e.to_string()))?;
    let mut out = Vec::new();
    // Read one byte past the limit to tell an oversized payload from an exact fit.
    decoder
        .take((max_bytes as u64).saturating_add(1))
        .read_to_end(&mut out)
        .map_err(|e| Error::CompressionError(e.to_string()))?;
    assert_within_limit(out.len(), max_bytes)?;
    Ok(out)
}

fn assert_within_limit(len: usize, max_bytes: usize) -> Result<(), Error> {
    if len > max_bytes {
        return Err(Error::DecompressedTooLarge(max_bytes as u64));
    }
    Ok(())
}

// A JVM bundle compresses each part on its own. A reader takes one part out of the payload as
// written, and the size estimate reads the mapping size from the header of the mapping's frame. A
// v1 container or a compressed v2 container hides both, so the estimate would leave out the mapping.
fn assert_container_holds_parts_as_written(
    data: &[u8],
    version: u32,
    compression: Compression,
) -> Result<(), Error> {
    if is_data_type(data, SymbolDataType::JvmBundle)
        && (version != VERSION || compression != Compression::None)
    {
        return Err(Error::UnsupportedContainer(format!(
            "{:?}",
            SymbolDataType::JvmBundle
        )));
    }
    Ok(())
}

fn read_version(buffer: &[u8]) -> Result<u32, Error> {
    assert_at_least_as_long_as(MAGIC.len() + 4, buffer.len())?;
    assert_has_magic(buffer)?;
    Ok(u32::from_le_bytes(
        buffer[MAGIC.len()..MAGIC.len() + 4].try_into().unwrap(),
    ))
}

fn assert_has_magic(buffer: &[u8]) -> Result<(), Error> {
    if &buffer[..MAGIC.len()] != MAGIC {
        return Err(Error::InvalidMagic);
    }
    Ok(())
}

fn is_data_type(buffer: &[u8], data_type: SymbolDataType) -> bool {
    assert_data_type_impl(buffer, data_type).is_ok()
}

fn assert_data_type_impl(buffer: &[u8], expected_type: SymbolDataType) -> Result<(), Error> {
    // Type field sits at the same offset in both v1 and v2 (after MAGIC + VERSION)
    let type_offset = MAGIC.len() + 4;
    let data_type = u32::from_le_bytes(buffer[type_offset..type_offset + 4].try_into().unwrap());
    if data_type != expected_type as u32 {
        Err(Error::InvalidDataType(
            data_type,
            format!("{expected_type:?}"),
        ))
    } else {
        Ok(())
    }
}

const fn v1_header_len() -> usize {
    // Magic + Version + Type
    MAGIC.len() + 4 + 4
}

const fn v2_header_len() -> usize {
    // Magic + Version + Type + Compression
    MAGIC.len() + 4 + 4 + 1
}
