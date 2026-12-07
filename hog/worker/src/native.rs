// Mirrors cli/src/debug_symbols/mod.rs and dsym/mod.rs; keep byte output identical.

use anyhow::Result;
use posthog_symbol_data::{write_symbol_data, AppleDsym, ElfDebugInfo};
use serde::Serialize;
use std::{
    fs,
    io::{Cursor, Read, Write},
    ops::Range,
    path::Path,
    sync::Arc,
};
use symbolic::debuginfo::{dwarf::Dwarf, Archive, FileFormat, Object, ObjectKind};

use crate::{
    node,
    sources::{self, SourceFiles},
    upload::Container,
};

const ELF_MAGIC: [u8; 4] = *b"\x7fELF";
// Thin little-endian Mach-O with 64-bit and 32-bit headers, and the 32-bit fat header. A
// big-endian Mach-O and a 64-bit fat file are not native files to posthog-cli.
const FAT_MAGIC: [u8; 4] = [0xca, 0xfe, 0xba, 0xbe];
const MACHO_MAGICS: [[u8; 4]; 3] = [
    [0xcf, 0xfa, 0xed, 0xfe],
    [0xce, 0xfa, 0xed, 0xfe],
    FAT_MAGIC,
];
// Go's linker on macOS compresses DWARF into sections with this prefix. A section name sits in
// the section headers as written, so a scan of the bytes finds it.
const COMPRESSED_DWARF_MARKER: &[u8] = b"__zdebug_";
const DWARF_ENTRY: &str = "dwarf";

#[derive(Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Format {
    Elf,
    Macho,
}

pub fn magic_format(path: &Path) -> Option<Format> {
    let mut magic = [0u8; 4];
    fs::File::open(path).ok()?.read_exact(&mut magic).ok()?;
    format_of(&magic)
}

pub fn format_of(magic: &[u8; 4]) -> Option<Format> {
    if *magic == ELF_MAGIC {
        Some(Format::Elf)
    } else if MACHO_MAGICS.contains(magic) {
        Some(Format::Macho)
    } else {
        None
    }
}

// The file is shared, so the slices of a fat file hold it once.
pub struct Binary {
    file: Arc<Vec<u8>>,
    range: Range<usize>,
    format: Format,
    // A slice of a dSYM bundle reads its sources from the whole file, so every architecture of a
    // fat file carries the sources of all of them, as `posthog-cli dsym upload` packs them.
    from_dsym: bool,
}

impl Binary {
    pub fn new(file: Arc<Vec<u8>>, range: Range<usize>, format: Format, from_dsym: bool) -> Self {
        Binary {
            file,
            range,
            format,
            from_dsym,
        }
    }

    pub fn format(&self) -> Format {
        self.format
    }

    pub fn size(&self) -> usize {
        self.range.len()
    }

    fn data(&self) -> &[u8] {
        &self.file[self.range.clone()]
    }

    pub fn source_paths(&self) -> Result<Vec<String>> {
        if self.from_dsym {
            sources::extract(&self.file, sources::Filter::Dsym)
        } else {
            sources::extract(self.data(), sources::Filter::Native)
        }
    }
}

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Problem {
    BunExecutable,
    NoDebugInfo,
    NoBuildId,
    MissingUuid,
    CompressedDwarf,
    UnparseableSlice,
}

pub enum Candidate {
    Problem(Problem),
    Valid { debug_id: String, binary: Binary },
}

// symbolic hands out an object's bytes as a slice of the bytes it parsed.
pub fn range_within(whole: &[u8], part: &[u8]) -> Range<usize> {
    let start = (part.as_ptr() as usize).saturating_sub(whole.as_ptr() as usize);

    start..start + part.len()
}

pub fn candidates(path: &Path) -> Result<Vec<Candidate>, String> {
    let file = Arc::new(node::read(path)?);
    let archive = Archive::parse(&file).map_err(|error| error.to_string())?;

    let mut candidates = Vec::new();
    for object in archive.objects() {
        let object = match object {
            Ok(object) => object,
            // The other architectures of a fat file stay usable. A thin file is its only object.
            Err(_) if file.starts_with(&FAT_MAGIC) => {
                candidates.push(Candidate::Problem(Problem::UnparseableSlice));
                continue;
            }
            Err(error) => return Err(error.to_string()),
        };
        let format = match object.file_format() {
            FileFormat::Elf => Format::Elf,
            FileFormat::MachO => Format::Macho,
            _ => continue,
        };
        if !matches!(
            object.kind(),
            ObjectKind::Executable | ObjectKind::Library | ObjectKind::Debug
        ) {
            continue;
        }

        if is_compiled_bun_app(&object) {
            candidates.push(Candidate::Problem(Problem::BunExecutable));
            continue;
        }
        candidates.push(match problem(&object, format) {
            Some(problem) => Candidate::Problem(problem),
            None => {
                // Chunk ids are case-sensitive in PostHog: ELF ids are lowercase and Mach-O ids
                // uppercase, as the SDKs report them.
                let debug_id = match format {
                    Format::Macho => object.debug_id().to_string().to_uppercase(),
                    Format::Elf => object.debug_id().to_string(),
                };
                let range = range_within(&file, object.data());
                Candidate::Valid {
                    debug_id,
                    binary: Binary::new(file.clone(), range, format, false),
                }
            }
        });
    }
    Ok(candidates)
}

// Only hog: `bun build --compile` stores the app in a `.bun` section (`__BUN,__bun` on macOS)
// that ends with this marker. The plain Bun runtime ships the section empty.
const BUN_MARKER: &[u8] = b"\n---- Bun! ----\n";

fn is_compiled_bun_app(object: &Object<'_>) -> bool {
    let section = match object {
        Object::Elf(elf) => elf.raw_section("bun"),
        Object::MachO(macho) => macho.raw_section("bun"),
        _ => None,
    };
    section.is_some_and(|section| {
        let end = section
            .data
            .iter()
            .rposition(|&byte| byte != 0)
            .map_or(0, |last| last + 1);
        section.data[..end].ends_with(BUN_MARKER)
    })
}

// Whether any object in the file is a program `bun build --compile` wrote. `pair.rs` asks it of the
// executable beside a map.
pub fn is_compiled_bun_program(file: &[u8]) -> bool {
    Archive::parse(file).is_ok_and(|archive| {
        archive
            .objects()
            .flatten()
            .any(|object| is_compiled_bun_app(&object))
    })
}

fn problem(object: &Object<'_>, format: Format) -> Option<Problem> {
    if !object.has_debug_info() {
        let compressed = format == Format::Macho
            && object
                .data()
                .windows(COMPRESSED_DWARF_MARKER.len())
                .any(|window| window == COMPRESSED_DWARF_MARKER);
        return Some(if compressed {
            Problem::CompressedDwarf
        } else {
            Problem::NoDebugInfo
        });
    }

    // symbolic derives a debug id from the contents of an ELF without a build id, which no SDK
    // can reproduce when the program runs, so the code id decides for ELF.
    let unidentified =
        (format == Format::Elf && object.code_id().is_none()) || object.debug_id().is_nil();
    unidentified.then_some(match format {
        Format::Macho => Problem::MissingUuid,
        Format::Elf => Problem::NoBuildId,
    })
}

// A zip with the binary as `dwarf` and the sources after it, in the container of its format.
pub fn pack(
    binary: &Binary,
    sources: Option<&SourceFiles>,
    folder: Option<&Path>,
) -> Result<Container> {
    let mut buffer = Cursor::new(Vec::new());
    {
        let mut zip = zip::ZipWriter::new(&mut buffer);
        let options = zip::write::SimpleFileOptions::default()
            .compression_method(zip::CompressionMethod::Deflated);

        zip.start_file(DWARF_ENTRY, options)?;
        zip.write_all(binary.data())?;
        if let Some(sources) = sources {
            sources::add_to_zip(&mut zip, sources)?;
        }
        zip.finish()?;
    }

    let data = buffer.into_inner();
    let container = match binary.format {
        Format::Macho => write_symbol_data(AppleDsym { data })?,
        Format::Elf => write_symbol_data(ElfDebugInfo { data })?,
    };

    Container::write(&container, folder)
}

#[cfg(test)]
pub(crate) mod test_support {

    const ET_EXEC: u16 = 2;
    const EM_X86_64: u16 = 0x3e;
    const SHT_PROGBITS: u32 = 1;
    const SHT_STRTAB: u32 = 3;
    const ELF_HEADER_SIZE: u64 = 64;

    fn section_header(name: u32, kind: u32, offset: u64, size: u64) -> Vec<u8> {
        let mut header = Vec::with_capacity(64);
        header.extend_from_slice(&name.to_le_bytes());
        header.extend_from_slice(&kind.to_le_bytes());
        header.extend_from_slice(&[0; 16]);
        header.extend_from_slice(&offset.to_le_bytes());
        header.extend_from_slice(&size.to_le_bytes());
        header.extend_from_slice(&[0; 24]);
        header
    }

    pub(crate) fn elf_with_bun_section(bun: &[u8]) -> Vec<u8> {
        let names = b"\0.bun\0.shstrtab\0";
        let names_offset = ELF_HEADER_SIZE + bun.len() as u64;
        let headers_offset = names_offset + names.len() as u64;

        let mut file = vec![0x7f, b'E', b'L', b'F', 2, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0];
        file.extend_from_slice(&ET_EXEC.to_le_bytes());
        file.extend_from_slice(&EM_X86_64.to_le_bytes());
        file.extend_from_slice(&1u32.to_le_bytes());
        file.extend_from_slice(&[0; 16]);
        file.extend_from_slice(&headers_offset.to_le_bytes());
        file.extend_from_slice(&0u32.to_le_bytes());
        file.extend_from_slice(&(ELF_HEADER_SIZE as u16).to_le_bytes());
        file.extend_from_slice(&[0; 4]);
        for value in [64u16, 3, 2] {
            file.extend_from_slice(&value.to_le_bytes());
        }
        file.extend_from_slice(bun);
        file.extend_from_slice(names);
        file.extend(section_header(0, 0, 0, 0));
        file.extend(section_header(
            1,
            SHT_PROGBITS,
            ELF_HEADER_SIZE,
            bun.len() as u64,
        ));
        file.extend(section_header(
            6,
            SHT_STRTAB,
            names_offset,
            names.len() as u64,
        ));
        file
    }

    // A compiled Bun program, and the plain Bun runtime, whose section is empty.
    pub(crate) fn compiled_bun_elf() -> Vec<u8> {
        elf_with_bun_section(&[b"module graph".as_slice(), super::BUN_MARKER, &[0; 8]].concat())
    }

    pub(crate) fn bun_runtime_elf() -> Vec<u8> {
        elf_with_bun_section(&[0; 64])
    }
}

#[cfg(test)]
mod tests {
    use super::test_support::{bun_runtime_elf, compiled_bun_elf};
    use super::{candidates, Candidate, Problem};

    #[test]
    fn a_compiled_bun_app_is_reported_and_the_bun_runtime_is_not() {
        for (case, file, reported) in [
            ("compiled app", compiled_bun_elf(), true),
            ("runtime", bun_runtime_elf(), false),
        ] {
            let path =
                std::env::temp_dir().join(format!("hog-worker-bun-{}", uuid::Uuid::new_v4()));
            std::fs::write(&path, file).unwrap();

            let found = candidates(&path).unwrap();
            std::fs::remove_file(&path).unwrap();
            assert_eq!(
                matches!(
                    found.as_slice(),
                    [Candidate::Problem(Problem::BunExecutable)]
                ),
                reported,
                "{case}"
            );
        }
    }
}
