use std::io::{self, Write};
use std::sync::{Arc, Mutex};

use common_log_redaction::{ScrubbingFields, ScrubbingMakeWriter};
use serde_json::{json, Value};
use tracing_subscriber::fmt::writer::MakeWriterExt;
use tracing_subscriber::fmt::MakeWriter;
use tracing_subscriber::layer::SubscriberExt;

#[derive(Clone, Default)]
struct Buffer(Arc<Mutex<Vec<u8>>>);

impl Buffer {
    fn text(&self) -> String {
        String::from_utf8(self.0.lock().unwrap().clone()).unwrap()
    }
}

impl io::Write for Buffer {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(buf);
        Ok(buf.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

impl<'a> MakeWriter<'a> for Buffer {
    type Writer = Buffer;

    fn make_writer(&'a self) -> Self::Writer {
        self.clone()
    }
}

#[derive(Debug)]
struct FetchFailed(io::Error);

impl std::fmt::Display for FetchFailed {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("fetch failed")
    }
}

impl std::error::Error for FetchFailed {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        Some(&self.0)
    }
}

fn log_failed_fetch() {
    let span = tracing::info_span!("fetch", api_key = "fake-span-key", attempt = 2);
    let _entered = span.enter();
    let url = "https://user:fake-pw@example.com/a?token=fake-token&page=2";
    tracing::warn!(url, status = 500, "fetch from {url} failed");
}

fn json_lines(buffer: &Buffer) -> Vec<Value> {
    buffer
        .text()
        .lines()
        .map(|line| serde_json::from_str(line).expect(line))
        .collect()
}

#[test]
fn scrubs_a_flattened_json_event_and_its_current_span() {
    let buffer = Buffer::default();
    let layer = tracing_subscriber::fmt::layer()
        .with_writer(ScrubbingMakeWriter::new(
            buffer.clone().with_max_level(tracing::Level::WARN),
        ))
        .json()
        .flatten_event(true)
        .with_current_span(true);
    let subscriber = tracing_subscriber::registry().with(layer);
    tracing::subscriber::with_default(subscriber, log_failed_fetch);

    let lines = json_lines(&buffer);
    assert_eq!(lines.len(), 1, "{lines:?}");
    let line = &lines[0];
    let scrubbed_url = "https://example.com/a?token=[REDACTED]&page=2";
    assert_eq!(line["url"], scrubbed_url);
    assert_eq!(line["message"], format!("fetch from {scrubbed_url} failed"));
    assert_eq!(line["status"], json!(500));
    assert_eq!(line["span"]["api_key"], "[REDACTED]");
    assert_eq!(line["span"]["attempt"], json!(2));
    assert!(!buffer.text().contains("fake"), "{}", buffer.text());
}

#[test]
fn scrubs_credentials_inside_escaped_json_fields() {
    let buffer = Buffer::default();
    let layer = tracing_subscriber::fmt::layer()
        .with_writer(ScrubbingMakeWriter::new(buffer.clone()))
        .json();
    let subscriber = tracing_subscriber::registry().with(layer);
    tracing::subscriber::with_default(subscriber, || {
        let request_body = r#"{"authorization":"Bearer abcdefghijklmnopqrstuvwxyz"}"#;
        tracing::warn!(request_body, "flags request");
        let response_body = r#"{"url":"https://user:pa\"ss@example.com/a"}"#;
        tracing::warn!(response_body, "fetch failed");
        let response_body = r#"{"url":"https://user:12\"ab@example.com/a"}"#;
        tracing::warn!(response_body, "fetch failed");
    });

    let fields: Vec<Value> = json_lines(&buffer)
        .into_iter()
        .map(|line| line["fields"].clone())
        .collect();
    assert_eq!(
        fields[0]["request_body"],
        r#"{"authorization":"Bearer [REDACTED]"}"#
    );
    assert_eq!(fields.len(), 3, "{fields:?}");
    for field in &fields[1..] {
        assert_eq!(field["response_body"], r#"{"url":"https://example.com/a"}"#);
    }
}

#[test]
fn writes_a_fixed_line_for_text_that_is_not_json() {
    let buffer = Buffer::default();
    let mut writer = ScrubbingMakeWriter::new(buffer.clone()).make_writer();
    writer
        .write_all(b"password=fake-pw https://user:fake@example.com\n")
        .unwrap();
    assert_eq!(
        buffer.text(),
        "{\"level\":\"WARN\",\"message\":\"[REDACTED] unparseable log line\"}\n"
    );
}

#[test]
fn scrubs_event_and_span_fields_in_coloured_text() {
    let buffer = Buffer::default();
    let layer = tracing_subscriber::fmt::layer()
        .with_writer(buffer.clone())
        .with_ansi(true)
        .fmt_fields(ScrubbingFields);
    let subscriber = tracing_subscriber::registry().with(layer);
    tracing::subscriber::with_default(subscriber, || {
        log_failed_fetch();
        tracing::info!(password = "fake", "signed in");
        let shown = format_args!("{}", "\x1b[2Jcleared");
        tracing::info!(shown, "{}", "\x1b]0;title\x07");
        tracing::info!(message = "\x1b[1Arewritten");
        tracing::info!(shown = format_args!("{}", "\u{9b}2J\x7f"), "c1");
        let cause = io::Error::other("connect to https://user:fake-pw@example.com refused");
        let failed = FetchFailed(io::Error::other(FetchFailed(cause)));
        let error: &(dyn std::error::Error + 'static) = &failed;
        tracing::warn!(error, "upstream");
    });

    let output = buffer.text();
    assert!(output.contains("\x1b["), "{output}");
    assert!(
        output.contains("fetch from https://example.com/a?token=[REDACTED]&page=2 failed"),
        "{output}"
    );
    assert!(
        output.contains(r#"url="https://example.com/a?token=[REDACTED]&page=2""#),
        "{output}"
    );
    assert!(output.contains("status=500"), "{output}");
    assert!(output.contains(r#"api_key="[REDACTED]""#), "{output}");
    assert!(output.contains(r#"password="[REDACTED]""#), "{output}");
    assert!(!output.contains("fake"), "{output}");
    assert!(output.contains(r"\x1b]0;title\x07"), "{output}");
    assert!(output.contains(r"shown=\x1b[2Jcleared"), "{output}");
    assert!(output.contains(r"\x1b[1Arewritten"), "{output}");
    assert!(output.contains(r"shown=\u{9b}2J\x7f"), "{output}");
    assert!(!output.contains('\u{9b}'), "{output}");
    assert!(
        output.contains(
            "error=fetch failed error.sources=[fetch failed, connect to https://example.com refused]"
        ),
        "{output}"
    );
}
