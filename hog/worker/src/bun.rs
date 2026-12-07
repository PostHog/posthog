// Only hog: whether a file is a program `bun build --compile` wrote. Bun stores the app in a section,
// `.bun` in an ELF or PE file and `__BUN,__bun` in a Mach-O file, and the app ends with BUN_MARKER,
// followed by zeros up to the end of the section. The plain Bun runtime ships the section empty.
//
// The reader follows only the headers that lead to that section, instead of a full parse. Every walk
// stops after the count its header gives, or at an entry that leaves the file, so a malformed file
// costs one short pass. Bun builds 64-bit little-endian programs only, so other layouts never count.

pub(crate) const BUN_MARKER: &[u8] = b"\n---- Bun! ----\n";

const ELF_MAGIC: &[u8] = b"\x7fELF";
const MACHO_MAGIC: &[u8] = &[0xcf, 0xfa, 0xed, 0xfe];
const PE_MAGIC: &[u8] = b"MZ";

const ELF_64_LITTLE_ENDIAN: [u8; 2] = [2, 1];
const ELF_BUN_SECTION: &[u8] = b".bun\0";

const MACHO_HEADER_LEN: usize = 32;
const LC_SEGMENT_64: u32 = 0x19;
const SEGMENT_LEN: usize = 72;
const SECTION_LEN: usize = 80;
const BUN_SEGMENT: [u8; 16] = padded(b"__BUN");
const BUN_SECTION: [u8; 16] = padded(b"__bun");

const PE_SIGNATURE: &[u8] = b"PE\0\0";
const COFF_HEADER_LEN: usize = 20;
const PE_SECTION_LEN: usize = 40;
const PE_BUN_SECTION: &[u8] = b".bun\0\0\0\0";

// Whether a file that starts with these bytes can be a compiled Bun program, so that a caller reads
// the rest of it only then.
pub fn has_program_magic(start: &[u8]) -> bool {
    [ELF_MAGIC, MACHO_MAGIC, PE_MAGIC]
        .iter()
        .any(|magic| start.starts_with(magic))
}

pub fn is_compiled_bun_program(file: &[u8]) -> bool {
    let section = if file.starts_with(ELF_MAGIC) {
        elf_section(file)
    } else if file.starts_with(MACHO_MAGIC) {
        macho_section(file)
    } else if file.starts_with(PE_MAGIC) {
        pe_section(file)
    } else {
        None
    };
    section.is_some_and(|section| {
        let end = section
            .iter()
            .rposition(|&byte| byte != 0)
            .map_or(0, |last| last + 1);
        section[..end].ends_with(BUN_MARKER)
    })
}

fn elf_section(file: &[u8]) -> Option<&[u8]> {
    if file.get(4..6)? != ELF_64_LITTLE_ENDIAN {
        return None;
    }
    let headers_at = u64_at(file, 0x28)?;
    let header_len = u64::from(u16_at(file, 0x3a)?);
    let count = u16_at(file, 0x3c)?;
    let names_index = u16_at(file, 0x3e)?;
    // The name, the file offset and the size of a section.
    let header = |index: u16| {
        let at = headers_at.checked_add(u64::from(index).checked_mul(header_len)?)?;
        let header = range(file, at, header_len)?;
        Some((u32_at(header, 0)?, u64_at(header, 24)?, u64_at(header, 32)?))
    };
    let (_, names_at, names_len) = header(names_index)?;
    let names = range(file, names_at, names_len)?;
    (0..count).find_map(|index| {
        let (name, at, len) = header(index)?;
        if !names
            .get(usize::try_from(name).ok()?..)?
            .starts_with(ELF_BUN_SECTION)
        {
            return None;
        }
        range(file, at, len)
    })
}

fn macho_section(file: &[u8]) -> Option<&[u8]> {
    let count = u32_at(file, 16)?;
    let commands_len = usize::try_from(u32_at(file, 20)?).ok()?;
    let commands = file.get(MACHO_HEADER_LEN..MACHO_HEADER_LEN.checked_add(commands_len)?)?;
    let mut at: usize = 0;
    for _ in 0..count {
        let command_len = usize::try_from(u32_at(commands, at.checked_add(4)?)?).ok()?;
        // A command shorter than its own 8-byte header would keep the walk where it is.
        if command_len < 8 {
            return None;
        }
        let command = commands.get(at..at.checked_add(command_len)?)?;
        if u32_at(command, 0)? == LC_SEGMENT_64 {
            if let Some(section) = segment_section(file, command) {
                return Some(section);
            }
        }
        at += command_len;
    }
    None
}

fn segment_section<'a>(file: &'a [u8], segment: &[u8]) -> Option<&'a [u8]> {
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
            range(file, u64::from(u32_at(section, 48)?), u64_at(section, 40)?)
        })
}

fn pe_section(file: &[u8]) -> Option<&[u8]> {
    let signature_at = usize::try_from(u32_at(file, 0x3c)?).ok()?;
    let coff_at = signature_at.checked_add(PE_SIGNATURE.len())?;
    if file.get(signature_at..coff_at)? != PE_SIGNATURE {
        return None;
    }
    let count = usize::from(u16_at(file, coff_at + 2)?);
    let optional_len = usize::from(u16_at(file, coff_at + 16)?);
    let table_at = coff_at
        .checked_add(COFF_HEADER_LEN)?
        .checked_add(optional_len)?;
    file.get(table_at..)?
        .chunks_exact(PE_SECTION_LEN)
        .take(count)
        .find_map(|section| {
            if section.get(..8)? != PE_BUN_SECTION {
                return None;
            }
            range(
                file,
                u64::from(u32_at(section, 20)?),
                u64::from(u32_at(section, 16)?),
            )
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
