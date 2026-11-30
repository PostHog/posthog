//! Benchmarks for removing the heavy content from over-cap AI events
//!
//! ## Usage
//!
//! ```bash
//! # Run all benchmarks
//! cargo bench -p capture --features bench-internals
//!
//! # Run only the 12 MB inputs
//! cargo bench -p capture --features bench-internals -- 12MB
//!
//! # Quick test mode (validates benchmarks without full measurement)
//! cargo bench -p capture --features bench-internals -- --test
//! ```
//!
//! ## Benchmarks
//!
//! Every input is redacted against a 12 MB cap, at 12 MB and 48 MB input sizes.
//!
//! | Benchmark | Input | Outcome |
//! |-----------|-------|---------|
//! | `redact/plain_text/{12MB,48MB}` | prose under `$ai_input` | redacted |
//! | `redact/base64_image/{12MB,48MB}` | base64 image in a nested message under `$ai_input` | redacted |
//! | `redact/escape_heavy/{12MB,48MB}` | escape-dense string under `$ai_output` | redacted |
//! | `redact/numeric_array/{12MB,48MB}` | huge number array under `$ai_tools` | redacted |
//! | `redact/many_tiny_keys/{12MB,48MB}` | tiny heavy key, then tiny top-level keys | still too large |
//! | `redact/many_tiny_keys_fitting/{12MB,48MB}` | tiny top-level keys just under the cap, then heavy filler | redacted |

use capture::v1::analytics::ai_content_redaction::{AiContentRedactor, Redaction};
use criterion::{black_box, criterion_group, criterion_main, BenchmarkId, Criterion, Throughput};
use serde_json::value::RawValue;

const MB: usize = 1_000_000;
const CAP: usize = 12 * MB;
const TINY_KEY_BYTES: usize = r#""k000000000":1,"#.len();

struct Case {
    name: &'static str,
    build: fn(usize) -> String,
    fits_the_cap: bool,
}

fn tiny_keys(bytes: usize) -> String {
    (0..bytes / TINY_KEY_BYTES)
        .map(|i| format!(r#""k{i:09}":1"#))
        .collect::<Vec<_>>()
        .join(",")
}

fn plain_text(size: usize) -> String {
    let text = "lorem ipsum dolor sit amet ".repeat(size / 27);
    format!(r#"{{"$ai_model":"m","$ai_input_tokens":10,"$ai_input":"{text}"}}"#)
}

fn base64_image(size: usize) -> String {
    let image = "QUJDRA".repeat(size / 6);
    format!(
        r#"{{"$ai_model":"m","$ai_input":[{{"role":"user","content":[{{"type":"image_url","image_url":{{"url":"data:image/png;base64,{image}"}}}}]}}]}}"#
    )
}

fn escape_heavy(size: usize) -> String {
    let escaped = r#"\"q\" \\ é \n"#.repeat(size / 14);
    format!(r#"{{"$ai_model":"m","$ai_output":"{escaped}"}}"#)
}

fn numeric_array(size: usize) -> String {
    let mut numbers = String::from("0");
    for i in (1..1_000_000).cycle() {
        if numbers.len() >= size {
            break;
        }
        numbers.push(',');
        numbers.push_str(&i.to_string());
    }
    format!(r#"{{"$ai_model":"m","$ai_tools":[{numbers}]}}"#)
}

fn many_tiny_keys(size: usize) -> String {
    format!(r#"{{"$ai_input":"x",{}}}"#, tiny_keys(size))
}

fn many_tiny_keys_fitting(size: usize) -> String {
    let kept = tiny_keys(CAP - 1_000);
    let filler = "x".repeat(size - kept.len() + 1_000);
    format!(r#"{{{kept},"$ai_input":"{filler}"}}"#)
}

const CASES: [Case; 6] = [
    Case {
        name: "plain_text",
        build: plain_text,
        fits_the_cap: true,
    },
    Case {
        name: "base64_image",
        build: base64_image,
        fits_the_cap: true,
    },
    Case {
        name: "escape_heavy",
        build: escape_heavy,
        fits_the_cap: true,
    },
    Case {
        name: "numeric_array",
        build: numeric_array,
        fits_the_cap: true,
    },
    Case {
        name: "many_tiny_keys",
        build: many_tiny_keys,
        fits_the_cap: false,
    },
    Case {
        name: "many_tiny_keys_fitting",
        build: many_tiny_keys_fitting,
        fits_the_cap: true,
    },
];

fn bench_redact(c: &mut Criterion) {
    let redactor = AiContentRedactor::new(CAP as u64);
    let mut group = c.benchmark_group("redact");
    group.sample_size(10);

    for size in [12 * MB, 48 * MB] {
        for case in &CASES {
            let properties = RawValue::from_string((case.build)(size)).unwrap();
            let bytes = properties.get().len();
            assert!(bytes > CAP, "{} input fits the cap", case.name);
            let redaction = redactor.redact(&properties);
            let as_expected = if case.fits_the_cap {
                matches!(redaction, Redaction::Redacted(_))
            } else {
                matches!(redaction, Redaction::StillTooLarge)
            };
            assert!(
                as_expected,
                "{} redacted to an unexpected outcome",
                case.name
            );

            group.throughput(Throughput::Bytes(bytes as u64));
            group.bench_with_input(
                BenchmarkId::new(case.name, format!("{}MB", size / MB)),
                &properties,
                |b, properties| b.iter(|| redactor.redact(black_box(properties))),
            );
        }
    }

    group.finish();
}

criterion_group!(benches, bench_redact);
criterion_main!(benches);
