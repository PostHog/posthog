use std::io;

use tracing::Metadata;
use tracing_subscriber::fmt::MakeWriter;

use crate::scrub_log_text;

#[derive(Clone, Debug, Default)]
pub struct ScrubbingMakeWriter<M> {
    inner: M,
}

impl<M> ScrubbingMakeWriter<M> {
    pub fn new(inner: M) -> Self {
        Self { inner }
    }
}

impl<'a, M: MakeWriter<'a>> MakeWriter<'a> for ScrubbingMakeWriter<M> {
    type Writer = ScrubbingWriter<M::Writer>;

    fn make_writer(&'a self) -> Self::Writer {
        ScrubbingWriter {
            inner: self.inner.make_writer(),
        }
    }

    fn make_writer_for(&'a self, meta: &Metadata<'_>) -> Self::Writer {
        ScrubbingWriter {
            inner: self.inner.make_writer_for(meta),
        }
    }
}

pub struct ScrubbingWriter<W> {
    inner: W,
}

impl<W: io::Write> io::Write for ScrubbingWriter<W> {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        match std::str::from_utf8(buf) {
            Ok(text) => self.inner.write_all(scrub_log_text(text).as_bytes())?,
            Err(_) => self.inner.write_all(&scrub_lossy(buf))?,
        }
        Ok(buf.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        self.inner.flush()
    }
}

fn scrub_lossy(buf: &[u8]) -> Vec<u8> {
    let mut scrubbed = Vec::with_capacity(buf.len());
    for chunk in buf.utf8_chunks() {
        scrubbed.extend_from_slice(scrub_log_text(chunk.valid()).as_bytes());
        scrubbed.extend_from_slice(chunk.invalid());
    }
    scrubbed
}

#[cfg(test)]
mod tests {
    use std::io;
    use std::sync::{Arc, Mutex};

    use tracing_subscriber::fmt::MakeWriter;
    use tracing_subscriber::layer::SubscriberExt;

    use super::ScrubbingMakeWriter;

    #[derive(Clone, Default)]
    struct Buffer(Arc<Mutex<Vec<u8>>>);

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

    fn log_failed_fetch() {
        let url = "https://user:pw@example.com/a?api_key=fake&page=2";
        tracing::warn!(url, "fetch from {url} failed");
        let quoted = "https://example.com/a?api_key=fake";
        tracing::warn!("fetch \"{quoted}\" failed");
        tracing::warn!(target = %url, "fetch failed");
    }

    fn emit(json: bool) -> String {
        let buffer = Buffer::default();
        let layer = tracing_subscriber::fmt::layer()
            .with_ansi(!json)
            .with_writer(ScrubbingMakeWriter::new(buffer.clone()));
        if json {
            let subscriber = tracing_subscriber::registry().with(layer.json());
            tracing::subscriber::with_default(subscriber, log_failed_fetch);
        } else {
            let subscriber = tracing_subscriber::registry().with(layer);
            tracing::subscriber::with_default(subscriber, log_failed_fetch);
        }
        let output = buffer.0.lock().unwrap().clone();
        String::from_utf8(output).unwrap()
    }

    #[test]
    fn scrubs_urls_in_formatted_lines() {
        for json in [false, true] {
            let output = emit(json);
            assert_eq!(output.lines().count(), 3, "{output}");
            for line in output.lines() {
                assert!(line.contains("example.com/a?api_key=[REDACTED]"), "{line}");
            }
            assert!(
                output.contains("example.com/a?api_key=[REDACTED]&page=2"),
                "{output}"
            );
            assert!(!output.contains("pw@"), "{output}");
            assert!(!output.contains("api_key=fake"), "{output}");
            if json {
                for line in output.lines() {
                    serde_json::from_str::<serde_json::Value>(line).expect(line);
                }
            }
        }
    }

    #[test]
    fn scrubs_credentials_inside_escaped_json_fields() {
        let buffer = Buffer::default();
        let layer = tracing_subscriber::fmt::layer()
            .with_ansi(false)
            .with_writer(ScrubbingMakeWriter::new(buffer.clone()))
            .json();
        let subscriber = tracing_subscriber::registry().with(layer);
        tracing::subscriber::with_default(subscriber, || {
            let request_body = r#"{"authorization":"Bearer abcdefghijklmnopqrstuvwxyz"}"#;
            tracing::warn!(request_body, "flags request");
            let url = r#"https://user:pa"ss@example.com/a"#;
            tracing::warn!(url, "fetch failed");
            let url = r#"https://user:12"ab@example.com/a"#;
            tracing::warn!(url, "fetch failed");
        });
        let output = String::from_utf8(buffer.0.lock().unwrap().clone()).unwrap();
        let fields: Vec<serde_json::Value> = output
            .lines()
            .map(|line| {
                serde_json::from_str::<serde_json::Value>(line).expect(line)["fields"].clone()
            })
            .collect();
        assert_eq!(
            fields[0]["request_body"], r#"{"authorization":"[REDACTED]"}"#,
            "{output}"
        );
        assert_eq!(fields[1]["url"], "https://example.com/a", "{output}");
        assert_eq!(fields[2]["url"], "https://example.com/a", "{output}");
    }

    #[test]
    fn scrubs_the_valid_text_around_an_invalid_byte() {
        let buffer = Buffer::default();
        let mut writer = ScrubbingMakeWriter::new(buffer.clone()).make_writer();
        let line = b"\xff url=https://user:pw@example.com/?token=fake done\n";
        io::Write::write_all(&mut writer, line).unwrap();
        let output = buffer.0.lock().unwrap().clone();
        assert_eq!(
            output,
            b"\xff url=https://example.com/?token=[REDACTED] done\n"
        );
    }
}
