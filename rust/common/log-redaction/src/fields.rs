use std::error::Error;
use std::fmt::{self, Debug};
use std::iter::successors;

use tracing::field::{Field, Visit};
use tracing_subscriber::field::RecordFields;
use tracing_subscriber::fmt::format::Writer;
use tracing_subscriber::fmt::FormatFields;

use crate::{is_credential_name, scrub_log_text, REDACTED};

#[derive(Clone, Copy, Debug, Default)]
pub struct ScrubbingFields;

impl<'writer> FormatFields<'writer> for ScrubbingFields {
    fn format_fields<R: RecordFields>(
        &self,
        mut writer: Writer<'writer>,
        fields: R,
    ) -> fmt::Result {
        let mut visitor = ScrubbingVisitor {
            writer: &mut writer,
            result: Ok(()),
            empty: true,
        };
        fields.record(&mut visitor);
        visitor.result
    }
}

struct ScrubbingVisitor<'a, 'writer> {
    writer: &'a mut Writer<'writer>,
    result: fmt::Result,
    empty: bool,
}

impl ScrubbingVisitor<'_, '_> {
    fn write(&mut self, field: &Field, value: &str, quoted: bool) {
        let name = field.name();
        if self.result.is_err() || name.starts_with("log.") {
            return;
        }
        let mut value = match is_credential_name(name) {
            true => REDACTED.to_owned(),
            false => scrub_log_text(value),
        };
        if (!quoted || name == "message") && self.writer.sanitizes_ansi_escapes() {
            value = escape_controls(&value);
        }
        let separator = if self.empty { "" } else { " " };
        self.empty = false;
        self.result = match (name, quoted) {
            ("message", _) => write!(self.writer, "{separator}{value}"),
            (_, true) => write!(self.writer, "{separator}{name}={value:?}"),
            (_, false) => write!(self.writer, "{separator}{name}={value}"),
        };
    }
}

impl Visit for ScrubbingVisitor<'_, '_> {
    fn record_str(&mut self, field: &Field, value: &str) {
        self.write(field, value, true);
    }

    fn record_debug(&mut self, field: &Field, value: &dyn Debug) {
        self.write(field, &format!("{value:?}"), false);
    }

    fn record_error(&mut self, field: &Field, value: &(dyn Error + 'static)) {
        let mut text = value.to_string();
        if let Some(source) = value.source() {
            let sources: Vec<String> = successors(Some(source), |&cause| cause.source())
                .map(|cause| cause.to_string())
                .collect();
            text.push_str(&format!(
                " {}.sources=[{}]",
                field.name(),
                sources.join(", ")
            ));
        }
        self.write(field, &text, false);
    }
}

fn escape_controls(text: &str) -> String {
    let mut escaped = String::with_capacity(text.len());
    for ch in text.chars() {
        match ch {
            '\x1b' | '\x07' | '\x08' | '\x0c' | '\x7f' => {
                escaped.push_str(&format!("\\x{:02x}", ch as u32))
            }
            '\u{80}'..='\u{9f}' => escaped.push_str(&format!("\\u{{{:x}}}", ch as u32)),
            ch => escaped.push(ch),
        }
    }
    escaped
}
