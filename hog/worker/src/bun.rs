// Only hog: whether a file is a program `bun build --compile` wrote. Bun stores the app in a section,
// `.bun` in an ELF or PE file and `__BUN,__bun` in a Mach-O file, and the app ends with BUN_MARKER,
// followed by zeros up to the end of the section. The plain Bun runtime ships the section empty.
//
// The reader follows only the headers that lead to that section, instead of a full parse, and reads
// them and the end of the section by offset, so it holds a few MiB of a file at most, however large
// the file is. Every walk stops after the count its header gives, or at an entry that leaves the
// file, so a malformed file costs one short pass. Bun builds 64-bit little-endian programs only, so
// other layouts never count.

use std::{
    fs,
    io::{Read, Seek, SeekFrom},
};

pub(crate) const BUN_MARKER: &[u8] = b"\n---- Bun! ----\n";

const ELF_MAGIC: &[u8] = b"\x7fELF";
const MACHO_MAGIC: &[u8] = &[0xcf, 0xfa, 0xed, 0xfe];
const FAT_MAGIC: &[u8] = &[0xca, 0xfe, 0xba, 0xbe];
const PE_MAGIC: &[u8] = b"MZ";

// Bun pads the app with fewer zeros than this, so the check reads only this much of the section.
const SECTION_TAIL_LEN: u64 = 64 * 1024;
// A Bun program's load commands and section headers take a few KiB, so a header that claims more
// than this is not read.
const MAX_HEADERS_LEN: usize = 4 * 1024 * 1024;
// The most one check reads, across every header and slice, so a file whose headers point at the
// same bytes again and again costs no more than this.
const READ_BUDGET: usize = 16 * 1024 * 1024;

const ELF_HEADER_LEN: usize = 64;
const ELF_SECTION_HEADER_LEN: usize = 64;
const ELF_64_LITTLE_ENDIAN: [u8; 2] = [2, 1];
const ELF_BUN_SECTION: &[u8] = b".bun\0";

const MACHO_HEADER_LEN: usize = 32;
const LC_SEGMENT_64: u32 = 0x19;
const SEGMENT_LEN: usize = 72;
const SECTION_LEN: usize = 80;
const BUN_SEGMENT: [u8; 16] = padded(b"__BUN");
const BUN_SECTION: [u8; 16] = padded(b"__bun");
const FAT_ARCH_LEN: usize = 20;

const PE_SIGNATURE: &[u8] = b"PE\0\0";
const COFF_HEADER_LEN: usize = 20;
const PE_SECTION_LEN: usize = 40;
const PE_BUN_SECTION: &[u8] = b".bun\0\0\0\0";

// The bytes at an offset of a file, or of a file already in memory.
pub trait ReadAt {
    fn read_at(&mut self, offset: u64, len: usize) -> Option<Vec<u8>>;
}

impl ReadAt for fs::File {
    fn read_at(&mut self, offset: u64, len: usize) -> Option<Vec<u8>> {
        self.seek(SeekFrom::Start(offset)).ok()?;
        let mut bytes = vec![0; len];
        self.read_exact(&mut bytes).ok()?;
        Some(bytes)
    }
}

impl ReadAt for &[u8] {
    fn read_at(&mut self, offset: u64, len: usize) -> Option<Vec<u8>> {
        range(self, offset, len as u64).map(<[u8]>::to_vec)
    }
}

// One slice of a universal file. A read must lie inside the slice, and its offsets count from the
// start of the slice, as the slice's own headers do.
struct Slice<'a, R> {
    file: &'a mut R,
    start: u64,
    len: u64,
}

impl<R: ReadAt> ReadAt for Slice<'_, R> {
    fn read_at(&mut self, offset: u64, len: usize) -> Option<Vec<u8>> {
        if offset.checked_add(len as u64)? > self.len {
            return None;
        }
        self.file.read_at(self.start.checked_add(offset)?, len)
    }
}

// Charges each read against READ_BUDGET, and fails a read past it.
struct Budgeted<'a, R> {
    file: &'a mut R,
    left: usize,
}

impl<R: ReadAt> ReadAt for Budgeted<'_, R> {
    fn read_at(&mut self, offset: u64, len: usize) -> Option<Vec<u8>> {
        self.left = self.left.checked_sub(len)?;
        self.file.read_at(offset, len)
    }
}

// Whether a file that starts with these bytes can be a compiled Bun program, so that a caller reads
// more of it only then.
pub fn has_program_magic(start: &[u8]) -> bool {
    [ELF_MAGIC, MACHO_MAGIC, FAT_MAGIC, PE_MAGIC]
        .iter()
        .any(|magic| start.starts_with(magic))
}

pub fn is_compiled_bun_program(file: &mut impl ReadAt) -> bool {
    holds_bun_app(&mut Budgeted {
        file,
        left: READ_BUDGET,
    })
}

fn holds_bun_app(file: &mut impl ReadAt) -> bool {
    let Some(magic) = file.read_at(0, 4) else {
        return false;
    };
    // A universal program, which `lipo` makes from one `bun build --compile` per architecture.
    if magic == FAT_MAGIC {
        return fat_slices(file)
            .unwrap_or_default()
            .into_iter()
            .any(|(start, len)| {
                let mut slice = Slice {
                    file: &mut *file,
                    start,
                    len,
                };
                let section = macho_section(&mut slice);
                ends_with_bun_app(&mut slice, section)
            });
    }
    let section = if magic == ELF_MAGIC {
        elf_section(file)
    } else if magic == MACHO_MAGIC {
        macho_section(file)
    } else if magic.starts_with(PE_MAGIC) {
        pe_section(file)
    } else {
        None
    };
    ends_with_bun_app(file, section)
}

// Whether the section, at its file offset and with its size, holds Bun's app.
fn ends_with_bun_app(file: &mut impl ReadAt, section: Option<(u64, u64)>) -> bool {
    let Some((at, len)) = section else {
        return false;
    };
    let tail_len = len.min(SECTION_TAIL_LEN);
    let Some(tail) = at
        .checked_add(len - tail_len)
        .and_then(|tail_at| file.read_at(tail_at, tail_len as usize))
    else {
        return false;
    };
    let end = tail
        .iter()
        .rposition(|&byte| byte != 0)
        .map_or(0, |last| last + 1);
    tail[..end].ends_with(BUN_MARKER)
}

// The file offset and the size of the `.bun` section.
fn elf_section(file: &mut impl ReadAt) -> Option<(u64, u64)> {
    let header = file.read_at(0, ELF_HEADER_LEN)?;
    if header.get(4..6)? != ELF_64_LITTLE_ENDIAN
        || usize::from(u16_at(&header, 0x3a)?) != ELF_SECTION_HEADER_LEN
    {
        return None;
    }
    let count = usize::from(u16_at(&header, 0x3c)?);
    let table = file.read_at(u64_at(&header, 0x28)?, count * ELF_SECTION_HEADER_LEN)?;
    // The name, the file offset and the size of a section.
    let section = |index: usize| {
        let entry = table.get(index.checked_mul(ELF_SECTION_HEADER_LEN)?..)?;
        Some((u32_at(entry, 0)?, u64_at(entry, 24)?, u64_at(entry, 32)?))
    };
    let (_, names_at, names_len) = section(usize::from(u16_at(&header, 0x3e)?))?;
    let names_len = usize::try_from(names_len)
        .ok()
        .filter(|&len| len <= MAX_HEADERS_LEN)?;
    let names = file.read_at(names_at, names_len)?;
    (0..count).find_map(|index| {
        let (name, at, len) = section(index)?;
        names
            .get(usize::try_from(name).ok()?..)?
            .starts_with(ELF_BUN_SECTION)
            .then_some((at, len))
    })
}

// The file offset and the size of the `__BUN,__bun` section.
fn macho_section(file: &mut impl ReadAt) -> Option<(u64, u64)> {
    let header = file.read_at(0, MACHO_HEADER_LEN)?;
    if header.get(..4)? != MACHO_MAGIC {
        return None;
    }
    let count = u32_at(&header, 16)?;
    let commands_len = usize::try_from(u32_at(&header, 20)?)
        .ok()
        .filter(|&len| len <= MAX_HEADERS_LEN)?;
    let commands = file.read_at(MACHO_HEADER_LEN as u64, commands_len)?;
    let mut at: usize = 0;
    for _ in 0..count {
        let command_len = usize::try_from(u32_at(&commands, at.checked_add(4)?)?).ok()?;
        // A command shorter than its own 8-byte header would keep the walk where it is.
        if command_len < 8 {
            return None;
        }
        let command = commands.get(at..at.checked_add(command_len)?)?;
        if u32_at(command, 0)? == LC_SEGMENT_64 {
            if let Some(section) = segment_section(command) {
                return Some(section);
            }
        }
        at += command_len;
    }
    None
}

fn segment_section(segment: &[u8]) -> Option<(u64, u64)> {
    if segment.get(8..24)? != BUN_SEGMENT {
        return None;
    }
    let count = usize::try_from(u32_at(segment, 64)?).ok()?;
    segment
        .get(SEGMENT_LEN..)?
        .chunks_exact(SECTION_LEN)
        .take(count)
        .find_map(|section| {
            if section.get(..16)? != BUN_SECTION || section.get(16..32)? != BUN_SEGMENT {
                return None;
            }
            Some((u64::from(u32_at(section, 48)?), u64_at(section, 40)?))
        })
}

// Where each architecture's slice starts in a universal Mach-O file, and its size. The header is
// big-endian.
fn fat_slices(file: &mut impl ReadAt) -> Option<Vec<(u64, u64)>> {
    let count = u32::from_be_bytes(file.read_at(4, 4)?.try_into().ok()?);
    let archs_len = usize::try_from(count)
        .ok()?
        .checked_mul(FAT_ARCH_LEN)
        .filter(|&len| len <= MAX_HEADERS_LEN)?;
    let archs = file.read_at(8, archs_len)?;
    let be_u32 = |arch: &[u8], at: usize| {
        Some(u64::from(u32::from_be_bytes(
            arch.get(at..at + 4)?.try_into().ok()?,
        )))
    };
    archs
        .chunks_exact(FAT_ARCH_LEN)
        .map(|arch| Some((be_u32(arch, 8)?, be_u32(arch, 12)?)))
        .collect()
}

// The file offset and the size of the `.bun` section.
fn pe_section(file: &mut impl ReadAt) -> Option<(u64, u64)> {
    let signature_at = u64::from(u32_at(&file.read_at(0x3c, 4)?, 0)?);
    let headers = file.read_at(signature_at, PE_SIGNATURE.len() + COFF_HEADER_LEN)?;
    if headers.get(..PE_SIGNATURE.len())? != PE_SIGNATURE {
        return None;
    }
    let count = usize::from(u16_at(&headers, 6)?);
    let optional_len = u64::from(u16_at(&headers, 20)?);
    let table_at = signature_at
        .checked_add(headers.len() as u64)?
        .checked_add(optional_len)?;
    let table = file.read_at(table_at, count * PE_SECTION_LEN)?;
    table.chunks_exact(PE_SECTION_LEN).find_map(|section| {
        if section.get(..8)? != PE_BUN_SECTION {
            return None;
        }
        Some((
            u64::from(u32_at(section, 20)?),
            u64::from(u32_at(section, 16)?),
        ))
    })
}

const fn padded(name: &[u8]) -> [u8; 16] {
    let mut padded = [0; 16];
    let mut index = 0;
    while index < name.len() {
        padded[index] = name[index];
        index += 1;
    }
    padded
}

fn range(bytes: &[u8], at: u64, len: u64) -> Option<&[u8]> {
    let at = usize::try_from(at).ok()?;
    bytes.get(at..at.checked_add(usize::try_from(len).ok()?)?)
}

fn u16_at(bytes: &[u8], at: usize) -> Option<u16> {
    Some(u16::from_le_bytes(
        bytes.get(at..at.checked_add(2)?)?.try_into().ok()?,
    ))
}

fn u32_at(bytes: &[u8], at: usize) -> Option<u32> {
    Some(u32::from_le_bytes(
        bytes.get(at..at.checked_add(4)?)?.try_into().ok()?,
    ))
}

fn u64_at(bytes: &[u8], at: usize) -> Option<u64> {
    Some(u64::from_le_bytes(
        bytes.get(at..at.checked_add(8)?)?.try_into().ok()?,
    ))
}

#[cfg(test)]
pub(crate) mod test_support {
    use super::{padded, BUN_MARKER};

    const CPU_TYPE_ARM64: u32 = 0x0100_000c;
    const MH_EXECUTE: u32 = 2;
    const LC_LOAD_DYLIB: u32 = 0xc;
    const IMAGE_FILE_MACHINE_AMD64: u16 = 0x8664;

    pub(crate) fn bun_app() -> Vec<u8> {
        [b"module graph".as_slice(), BUN_MARKER, &[0; 8]].concat()
    }

    fn macho_header(commands: u32, commands_len: u32) -> Vec<u8> {
        let mut file = super::MACHO_MAGIC.to_vec();
        for value in [CPU_TYPE_ARM64, 0, MH_EXECUTE, commands, commands_len, 0, 0] {
            file.extend_from_slice(&value.to_le_bytes());
        }
        file
    }

    // A Mach-O file with one segment, `__BUN`, that holds the `__bun` section.
    pub(crate) fn macho_with_bun_section(bun: &[u8]) -> Vec<u8> {
        let commands_len = (super::SEGMENT_LEN + super::SECTION_LEN) as u32;
        let mut file = macho_header(1, commands_len);
        file.extend_from_slice(&super::LC_SEGMENT_64.to_le_bytes());
        file.extend_from_slice(&commands_len.to_le_bytes());
        file.extend_from_slice(&padded(b"__BUN"));
        // The addresses, the file range and the protections, which the reader never reads.
        file.extend_from_slice(&[0; 40]);
        file.extend_from_slice(&1u32.to_le_bytes());
        file.extend_from_slice(&0u32.to_le_bytes());
        file.extend_from_slice(&padded(b"__bun"));
        file.extend_from_slice(&padded(b"__BUN"));
        file.extend_from_slice(&0u64.to_le_bytes());
        file.extend_from_slice(&(bun.len() as u64).to_le_bytes());
        let data_at = super::MACHO_HEADER_LEN as u32 + commands_len;
        file.extend_from_slice(&data_at.to_le_bytes());
        file.extend_from_slice(&[0; 28]);
        file.extend_from_slice(bun);
        file
    }

    // A Mach-O file whose first load command, a dylib, gives its size as 0. A parser that trusts the
    // size reads that command again for each of the 100,000 commands the header counts, and scans
    // the dylib's 4 MiB name each time.
    pub(crate) fn macho_with_a_command_that_never_advances() -> Vec<u8> {
        const COMMANDS: u32 = 100_000;
        const NAME_AT: u32 = 24;
        let mut file = macho_header(COMMANDS, COMMANDS * 8);
        for value in [LC_LOAD_DYLIB, 0, NAME_AT, 0, 0, 0] {
            file.extend_from_slice(&value.to_le_bytes());
        }
        file.resize(file.len() + 4 * 1024 * 1024, b'a');
        file.push(0);
        file
    }

    // A universal Mach-O file with one slice per architecture, as `lipo` writes it.
    pub(crate) fn universal_macho(slices: &[Vec<u8>]) -> Vec<u8> {
        const CPU_TYPE_X86_64: u32 = 0x0100_0007;
        let mut file = super::FAT_MAGIC.to_vec();
        file.extend_from_slice(&(slices.len() as u32).to_be_bytes());
        let mut at = 8 + super::FAT_ARCH_LEN * slices.len();
        for (slice, cpu) in slices.iter().zip([CPU_TYPE_ARM64, CPU_TYPE_X86_64]) {
            for value in [cpu, 0, at as u32, slice.len() as u32, 0] {
                file.extend_from_slice(&value.to_be_bytes());
            }
            at += slice.len();
        }
        slices
            .iter()
            .for_each(|slice| file.extend_from_slice(slice));
        file
    }

    // A universal Mach-O file whose 200,000 architectures all point at one slice, which holds 4 MiB of
    // load commands and no segment, so each pass over a slice reads and walks all of them.
    pub(crate) fn universal_macho_repeating_one_slice() -> Vec<u8> {
        const ARCHS: u32 = 200_000;
        const LC_UUID: u32 = 0x1b;
        let commands_len = (super::MAX_HEADERS_LEN - 64) as u32;
        let slice_at = 8 + super::FAT_ARCH_LEN as u32 * ARCHS;
        let mut file = super::FAT_MAGIC.to_vec();
        file.extend_from_slice(&ARCHS.to_be_bytes());
        for _ in 0..ARCHS {
            for value in [CPU_TYPE_ARM64, 0, slice_at, 32 + commands_len, 0] {
                file.extend_from_slice(&value.to_be_bytes());
            }
        }
        file.extend(macho_header(commands_len / 8, commands_len));
        for _ in 0..commands_len / 8 {
            file.extend_from_slice(&LC_UUID.to_le_bytes());
            file.extend_from_slice(&8u32.to_le_bytes());
        }
        file
    }

    // A universal file whose only slice, by its declared size, ends where its Bun section starts.
    pub(crate) fn universal_macho_with_section_past_its_slice() -> Vec<u8> {
        let mut file = universal_macho(&[macho_with_bun_section(&bun_app())]);
        let header_len = super::MACHO_HEADER_LEN + super::SEGMENT_LEN + super::SECTION_LEN;
        // The size of the first architecture's slice.
        file[20..24].copy_from_slice(&(header_len as u32).to_be_bytes());
        file
    }

    // A PE file with one section, `.bun`, and no optional header.
    pub(crate) fn pe_with_bun_section(bun: &[u8]) -> Vec<u8> {
        const SIGNATURE_AT: usize = 0x40;
        let data_at = SIGNATURE_AT + 4 + super::COFF_HEADER_LEN + super::PE_SECTION_LEN;
        let mut file = vec![0; SIGNATURE_AT];
        file[..2].copy_from_slice(super::PE_MAGIC);
        file[0x3c..SIGNATURE_AT].copy_from_slice(&(SIGNATURE_AT as u32).to_le_bytes());
        file.extend_from_slice(super::PE_SIGNATURE);
        file.extend_from_slice(&IMAGE_FILE_MACHINE_AMD64.to_le_bytes());
        file.extend_from_slice(&1u16.to_le_bytes());
        // The time stamp and the symbol table, then no optional header and no characteristics.
        file.extend_from_slice(&[0; 16]);
        file.extend_from_slice(super::PE_BUN_SECTION);
        for value in [bun.len(), 0, bun.len(), data_at] {
            file.extend_from_slice(&(value as u32).to_le_bytes());
        }
        // Relocations, line numbers and characteristics.
        file.extend_from_slice(&[0; 16]);
        file.extend_from_slice(bun);
        file
    }
}
