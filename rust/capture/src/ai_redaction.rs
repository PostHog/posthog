use std::{borrow::Cow, sync::LazyLock};

use regex::bytes::Regex;

use crate::v0_request::{is_ai_event, AI_LANE_NAME_PREFIX};

static CREDENTIAL: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?x-u)",
        r"sk-(?:ant|proj|admin|svcacct|or-v1)-[[:alnum:]_-]{20,}",
        r"|(?:gsk_|xai-)[[:alnum:]_-]{20,}",
        r"|(?:AIza|phx_)[[:alnum:]_-]{30,}",
        r"|Bearer[\x20\t]+[[:alnum:]_.+~/=-]{20,}",
    ))
    .expect("valid credential pattern")
});

// Both callers supply serialized event JSON. Splicing just the matches preserves
// duplicate keys, arbitrary numbers and nesting that capture v1 passes through.
pub(crate) fn redact_event_data(event: &str, data: &mut String) {
    if !is_ai_event(event) {
        return;
    }
    let mut otel = None;
    let mut output = String::new();
    let mut copied = 0;
    for (scope, start, raw) in property_strings(data) {
        // An ambiguous alias can precede the source marker in the object.
        if scope == Scope::OtelOnly
            && !*otel.get_or_insert_with(|| {
                property_strings(data).any(|(field, _, value)| {
                    field == Scope::Source
                        && ascii_units(value)
                            .map(|(_, b)| b)
                            .eq(b"otel".iter().copied())
                })
            })
        {
            continue;
        }
        redact_matches(raw, |from, to| {
            if copied == 0 {
                output.reserve_exact(data.len());
            }
            output.push_str(&data[copied..start + from]);
            output.push_str("[REDACTED]");
            copied = start + to;
        });
    }
    if copied != 0 {
        output.push_str(&data[copied..]);
        *data = output;
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Scope {
    Ai,
    OtelOnly,
    Source,
    Ignore,
}

fn property_strings(data: &str) -> impl Iterator<Item = (Scope, usize, &str)> {
    let mut depth = 0;
    let mut in_properties = false;
    let mut scope = Scope::Ignore;
    let mut pos = 0;
    std::iter::from_fn(move || {
        while let Some(&byte) = data.as_bytes().get(pos) {
            pos += 1;
            match byte {
                b'{' | b'[' => depth += 1,
                b'}' | b']' => depth -= 1,
                b'"' => {
                    let start = pos;
                    let tail = &data[start..];
                    let (end, _) = tail.match_indices('"').find(|&(i, _)| {
                        let backslashes = tail.as_bytes()[..i]
                            .iter()
                            .rev()
                            .take_while(|&&b| b == b'\\')
                            .count();
                        backslashes % 2 == 0
                    })?;
                    let raw = &tail[..end];
                    pos += end + 1;
                    if data[pos..].trim_ascii_start().starts_with(':') {
                        match depth {
                            1 => {
                                in_properties = raw == "properties";
                                scope = Scope::Ignore;
                            }
                            2 if in_properties => scope = property_scope(raw),
                            _ => {}
                        }
                    } else if scope != Scope::Ignore {
                        let field = if scope == Scope::Source && depth != 2 {
                            Scope::Ai
                        } else {
                            scope
                        };
                        return Some((field, start, raw));
                    }
                }
                _ => {}
            }
        }
        None
    })
}

fn property_scope(raw: &str) -> Scope {
    let key: Cow<'_, str> = if raw.contains('\\') {
        Cow::Owned(ascii_units(raw).map(|(_, b)| char::from(b)).collect())
    } else {
        Cow::Borrowed(raw)
    };
    match key.as_ref() {
        "$ai_ingestion_source" => Scope::Source,
        key if key.starts_with(AI_LANE_NAME_PREFIX) || is_ai_otel_attribute(key) => Scope::Ai,
        "events"
        | "final_result"
        | "tool_arguments"
        | "tool_response"
        | "agent_name"
        | "model_name"
        | "error.message"
        | "error.type"
        | "exception.message"
        | "exception.type"
        | "exception.stacktrace"
        | "server.address"
        | "telemetry.sdk.name"
        | "telemetry.sdk.version" => Scope::OtelOnly,
        _ => Scope::Ignore,
    }
}

// Keep these names in sync with nodejs/src/ingestion/pipelines/ai/otel/.
fn is_ai_otel_attribute(key: &str) -> bool {
    static INDEXED: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(concat!(
            r"(?x-u)\A(?:",
            r"gen_ai\.prompt\.[0-9]+\.(?:role|content|tool_call_id|tool_calls\.[0-9]+\..+)",
            r"|gen_ai\.completion\.[0-9]+\.(?:role|content|finish_reason)",
            r"|llm\.request\.functions\.[0-9]+\.(?:name|description|parameters)",
            r")\z"
        ))
        .expect("valid indexed OTel attribute pattern")
    });
    matches!(
        key,
        "gen_ai.input.messages"
            | "gen_ai.output.messages"
            | "gen_ai.system_instructions"
            | "gen_ai.tool.definitions"
            | "gen_ai.tool.call.arguments"
            | "gen_ai.tool.call.result"
            | "gen_ai.tool.name"
            | "gen_ai.agent.name"
            | "gen_ai.conversation.id"
            | "gen_ai.response.model"
            | "gen_ai.request.model"
            | "gen_ai.provider.name"
            | "gen_ai.system"
            | "gen_ai.response.finish_reasons"
            | "$otel_span_name"
            | "gen_ai.usage.input_tokens"
            | "gen_ai.usage.output_tokens"
            | "gen_ai.usage.prompt_tokens"
            | "gen_ai.usage.completion_tokens"
            | "gen_ai.usage.cache_read.input_tokens"
            | "gen_ai.usage.cache_creation.input_tokens"
            | "gen_ai.usage.cache_write.input_tokens"
            | "gen_ai.usage.reasoning.output_tokens"
            | "gen_ai.request.max_tokens"
            | "gen_ai.request.stream"
            | "ai.prompt"
            | "ai.prompt.messages"
            | "ai.prompt.tools"
            | "ai.response.text"
            | "ai.response.object"
            | "ai.response.toolCalls"
            | "ai.response.reasoning"
            | "ai.toolCall.name"
            | "ai.toolCall.args"
            | "ai.toolCall.result"
            | "ai.model.id"
            | "ai.model.provider"
            | "ai.telemetry.functionId"
            | "ai.response.finishReason"
            | "eve.session.id"
            | "pydantic_ai.all_messages"
            | "logfire.msg"
            | "anthropic.tool_result.content"
            | "anthropic.session.id"
            | "anthropic.message.stop_reason"
            | "anthropic.session.turn.stop_reason"
            | "llm.response.stop_reason"
            | "llm.response.finish_reason"
            | "traceloop.entity.input"
            | "traceloop.entity.output"
    ) || key
        .strip_prefix("ai.settings.context.")
        .or_else(|| key.strip_prefix("ai.telemetry.metadata."))
        .is_some_and(|name| {
            matches!(
                name,
                "$ai_session_id" | "$ai_prompt_name" | "$ai_prompt_version" | "$ai_span_name"
            )
        })
        || INDEXED.is_match(key.as_bytes())
}

fn redact_matches(raw: &str, mut replace: impl FnMut(usize, usize)) {
    // Only these JSON escapes can supply a byte used by the credential patterns.
    if !raw
        .match_indices('\\')
        .any(|(i, _)| matches!(raw.as_bytes().get(i + 1), Some(b'u' | b'/' | b't')))
    {
        for found in CREDENTIAL.find_iter(raw.as_bytes()) {
            replace(found.start(), found.end());
        }
        return;
    }
    let decoded = decode_ascii_escapes(raw);
    let mut offsets = ascii_units(raw).enumerate().peekable();
    let mut raw_offset = |at| {
        while offsets.next_if(|(i, _)| *i < at).is_some() {}
        offsets.peek().map_or(raw.len(), |(_, (offset, _))| *offset)
    };
    for found in CREDENTIAL.find_iter(&decoded) {
        replace(raw_offset(found.start()), raw_offset(found.end()));
    }
}

fn decode_ascii_escapes(mut raw: &str) -> Vec<u8> {
    let mut decoded = Vec::with_capacity(raw.len());
    while let Some((plain, escape)) = raw.split_once('\\') {
        decoded.extend_from_slice(plain.as_bytes());
        let Some((width, byte)) = ascii_escape(escape) else {
            return decoded;
        };
        decoded.push(byte);
        raw = &escape[width..];
    }
    decoded.extend_from_slice(raw.as_bytes());
    decoded
}

// The detectors use only ASCII. Other escapes delimit credentials, including lone
// UTF-16 surrogates that are valid in raw event properties but cannot form a Rust str.
fn ascii_escape(after_backslash: &str) -> Option<(usize, u8)> {
    Some(match after_backslash.as_bytes().first()? {
        b'u' => (
            5,
            u8::from_str_radix(after_backslash.get(1..5)?, 16).unwrap_or(0),
        ),
        b'/' => (1, b'/'),
        b't' => (1, b'\t'),
        _ => (1, 0),
    })
}

fn ascii_units(raw: &str) -> impl Iterator<Item = (usize, u8)> + '_ {
    let bytes = raw.as_bytes();
    let mut pos = 0;
    std::iter::from_fn(move || {
        let start = pos;
        let mut byte = *bytes.get(pos)?;
        pos += 1;
        if byte == b'\\' {
            let (width, decoded) = ascii_escape(&raw[pos..])?;
            pos += width;
            byte = decoded;
        }
        Some((start, byte))
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_rewrites_matching_value_bytes_under_ai_properties() {
        let fixture = r#"{ "distinct_id":"TOKEN", "properties":{
            "custom":{"$ai_input":"TOKEN"}, "$AI_input":"TOKEN",
            "\u0024ai_input":[{"TOKEN":"text TOKEN"}], "$ai_error":"TOKEN and TOKEN",
            "$ai_output":"{\"content\":\"TOKEN\"}", "gen_ai.input.messages":"TOKEN",
            "$ai_error":"\ud800TOKEN", "other":1e400, "$ai_cost":1.00 }, "extra":"TOKEN" }"#;
        let fake = format!("sk-proj-{}", "EXAMPLE".repeat(5));
        let original = fixture.replace("TOKEN", &fake);
        let expected = fixture
            .replace("text TOKEN", "text [REDACTED]")
            .replace("TOKEN and TOKEN", "[REDACTED] and [REDACTED]")
            .replace(r#"\"content\":\"TOKEN\""#, r#"\"content\":\"[REDACTED]\""#)
            .replace(
                r#""gen_ai.input.messages":"TOKEN""#,
                r#""gen_ai.input.messages":"[REDACTED]""#,
            )
            .replace(r"\ud800TOKEN", r"\ud800[REDACTED]")
            .replace("TOKEN", &fake);
        let mut data = original.clone();
        redact_event_data("$pageview", &mut data);
        assert_eq!(data, original);
        redact_event_data("$ai_generation", &mut data);
        assert_eq!(data, expected);
        redact_event_data("$ai_generation", &mut data);
        assert_eq!(data, expected);
    }

    #[test]
    fn otel_aliases_only_cover_known_fields_and_respect_the_source() {
        let key = format!("gsk_{}", "EXAMPLE".repeat(4));
        for (marker, is_otel) in [
            (r#","$ai_ingestion_source":"otel""#, true),
            (r#","$ai_ingestion_source":"native""#, false),
            ("", false),
        ] {
            let props = r#"{
                "gen_ai.prompt.0.tool_calls.2.arguments":"KNOWN", "ai.prompt.messages":"KNOWN",
                "ai.model.id":"KNOWN", "gen_ai.prompt.0.custom":"OTHER", "gen_ai.custom":"OTHER",
                "custom":{"ai.response.text":"OTHER","$ai_ingestion_source":"otel"},
                "events":"LEGACY", "tool_response":"LEGACY"MARKER
            }"#
            .replace("MARKER", marker);
            let input = |properties: &str| format!(r#"{{"properties":{properties}}}"#);
            let mut data = input(
                &props
                    .replace("KNOWN", &key)
                    .replace("LEGACY", &key)
                    .replace("OTHER", &key),
            );
            redact_event_data("$ai_span", &mut data);
            assert_eq!(
                data,
                input(
                    &props
                        .replace("KNOWN", "[REDACTED]")
                        .replace("LEGACY", if is_otel { "[REDACTED]" } else { &key })
                        .replace("OTHER", &key)
                )
            );
        }
    }

    #[test]
    fn preserves_text_and_escapes_around_multiple_matches() {
        let fixture = r#"{"properties":{"$ai_output":"\tété \"red\" TOKEN\nTOKEN\/雪\t"}}"#;
        let mut data = fixture.replace("TOKEN", &format!("gsk_{}", "EXAMPLE".repeat(4)));
        redact_event_data("$ai_generation", &mut data);
        assert_eq!(data, fixture.replace("TOKEN", "[REDACTED]"));
    }

    #[test]
    fn redacts_supported_shapes_including_json_escapes() {
        let suffix = "EXAMPLE".repeat(5);
        for prefix in [
            "sk-ant-",
            "sk-proj-",
            "sk-admin-",
            "sk-svcacct-",
            "sk-or-v1-",
            "gsk_",
            "xai-",
            "AIza",
            "phx_",
            "Bearer ",
            r"Bear\u0065r\u0020",
            r"Bearer\tfixture\/",
        ] {
            let mut data = format!(
                r#"{{"properties":{{"$ai_output":"{prefix}{suffix}","$ai_model":"sk-proj-demo"}}}}"#
            );
            redact_event_data("$ai_custom", &mut data);
            assert_eq!(
                data,
                r#"{"properties":{"$ai_output":"[REDACTED]","$ai_model":"sk-proj-demo"}}"#
            );
        }
    }
}
