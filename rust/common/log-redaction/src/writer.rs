use std::io;

use tracing::Metadata;
use tracing_subscriber::fmt::MakeWriter;

use crate::scrub_value;

const UNPARSEABLE_LINE: &[u8] = br#"{"level":"WARN","message":"[REDACTED] unparseable log line"}"#;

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
        let mut scrubbed = Vec::with_capacity(buf.len());
        for line in buf.split(|&byte| byte == b'\n') {
            if line.trim_ascii().is_empty() {
                continue;
            }
            match serde_json::from_slice(line) {
                Ok(value) => serde_json::to_writer(&mut scrubbed, &scrub_value("", value))?,
                Err(_) => scrubbed.extend_from_slice(UNPARSEABLE_LINE),
            }
            scrubbed.push(b'\n');
        }
        self.inner.write_all(&scrubbed)?;
        Ok(buf.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        self.inner.flush()
    }
}
