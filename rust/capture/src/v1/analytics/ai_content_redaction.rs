use std::borrow::Cow;
use std::fmt;

use serde::de::{self, Deserialize, DeserializeSeed, Deserializer, MapAccess, Visitor};
use serde_json::value::RawValue;

use crate::ai_event_limits::AI_HEAVY_PROPERTIES;

const REMOVAL_REASON_KEY: &str = "$ai_content_removal_reason";
const BYTES_BEFORE_REMOVAL_KEY: &str = "$ai_event_bytes_before_removal";
const EVENT_TOO_LARGE: &str = "event_too_large";
const MEMBER_PUNCTUATION: usize = r#""":,"#.len();

/// Removes the heavy AI content properties from an event's top-level
/// properties, in one pass that stops once the result cannot fit the cap.
#[derive(Debug, Clone, Copy)]
pub struct AiContentRedactor {
    max_bytes: usize,
}

#[must_use]
#[derive(Debug)]
pub enum Redaction {
    /// The properties without their heavy content, marked with the removal
    /// reason and original size, and at most `max_bytes` long.
    Redacted(Box<RawValue>),
    NothingToRemove,
    /// The kept properties alone pass the cap. Returned as soon as they do,
    /// so the rest of the object is not read.
    StillTooLarge,
    NotAnObject,
}

impl AiContentRedactor {
    pub fn new(max_bytes: u64) -> Self {
        Self {
            max_bytes: usize::try_from(max_bytes).unwrap_or(usize::MAX),
        }
    }

    /// Keys are decoded so an escaped or repeated heavy key cannot survive into
    /// ingestion, which decodes them too; values are carried over unparsed.
    pub fn redact(&self, properties: &RawValue) -> Redaction {
        let original = properties.get();
        let markers = format!(
            r#""{REMOVAL_REASON_KEY}":"{EVENT_TOO_LARGE}","{BYTES_BEFORE_REMOVAL_KEY}":{}}}"#,
            original.len()
        );
        let Some(member_budget) = self.max_bytes.checked_sub(markers.len()) else {
            return Redaction::StillTooLarge;
        };

        let mut kept = KeptMembers {
            out: vec![b'{'],
            member_budget,
            removed_any: false,
            over_budget: false,
        };
        let mut deserializer = serde_json::Deserializer::from_str(original);
        let scanned = (&mut kept)
            .deserialize(&mut deserializer)
            .and_then(|()| deserializer.end());

        if kept.over_budget {
            return Redaction::StillTooLarge;
        }
        if scanned.is_err() {
            return Redaction::NotAnObject;
        }
        if !kept.removed_any {
            return Redaction::NothingToRemove;
        }

        kept.out.extend_from_slice(markers.as_bytes());
        let redacted = String::from_utf8(kept.out)
            .ok()
            .and_then(|json| RawValue::from_string(json).ok());
        debug_assert!(
            redacted.is_some(),
            "members copied from validated JSON must form valid JSON"
        );
        match redacted {
            Some(redacted) => Redaction::Redacted(redacted),
            None => Redaction::NotAnObject,
        }
    }
}

/// Copies every kept member into `out` as `"key":value,` so the markers can
/// follow without a separator.
struct KeptMembers {
    out: Vec<u8>,
    member_budget: usize,
    removed_any: bool,
    // Serde can only end a visit early through an error, so this flag tells
    // that stop apart from invalid input.
    over_budget: bool,
}

impl KeptMembers {
    fn stop_over_budget<E: de::Error>(&mut self) -> Result<(), E> {
        self.over_budget = true;
        Err(E::custom("kept properties exceed the byte cap"))
    }
}

impl<'de> DeserializeSeed<'de> for &mut KeptMembers {
    type Value = ();

    fn deserialize<D: Deserializer<'de>>(self, deserializer: D) -> Result<(), D::Error> {
        deserializer.deserialize_map(self)
    }
}

impl<'de> Visitor<'de> for &mut KeptMembers {
    type Value = ();

    fn expecting(&self, formatter: &mut fmt::Formatter) -> fmt::Result {
        formatter.write_str("a JSON object")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<(), A::Error> {
        while let Some(Key(key)) = map.next_key()? {
            let value: &RawValue = map.next_value()?;
            if AI_HEAVY_PROPERTIES.contains(&key.as_ref()) {
                self.removed_any = true;
                continue;
            }
            if key == REMOVAL_REASON_KEY || key == BYTES_BEFORE_REMOVAL_KEY {
                continue;
            }

            // Re-escaping never shortens a key, so this rejects an oversized
            // member before any of it is copied; the exact check follows once
            // the key is written.
            if self.out.len() + key.len() + MEMBER_PUNCTUATION + value.get().len()
                > self.member_budget
            {
                return self.stop_over_budget();
            }
            serde_json::to_writer(&mut self.out, &key).map_err(de::Error::custom)?;
            self.out.push(b':');
            if self.out.len() + value.get().len() + 1 > self.member_budget {
                return self.stop_over_budget();
            }
            self.out.extend_from_slice(value.get().as_bytes());
            self.out.push(b',');
        }
        Ok(())
    }
}

struct Key<'de>(Cow<'de, str>);

impl<'de> Deserialize<'de> for Key<'de> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserializer.deserialize_str(KeyVisitor)
    }
}

struct KeyVisitor;

impl<'de> Visitor<'de> for KeyVisitor {
    type Value = Key<'de>;

    fn expecting(&self, formatter: &mut fmt::Formatter) -> fmt::Result {
        formatter.write_str("a property name")
    }

    fn visit_borrowed_str<E: de::Error>(self, key: &'de str) -> Result<Key<'de>, E> {
        Ok(Key(Cow::Borrowed(key)))
    }

    fn visit_str<E: de::Error>(self, key: &str) -> Result<Key<'de>, E> {
        Ok(Key(Cow::Owned(key.to_owned())))
    }
}

#[cfg(test)]
mod tests {
    use rstest::rstest;

    use super::*;

    const CAP: u64 = 4_000;

    fn redact(max_bytes: u64, properties: &str) -> Redaction {
        let properties = RawValue::from_string(properties.to_owned()).unwrap();
        AiContentRedactor::new(max_bytes).redact(&properties)
    }

    fn redacted_json(kept_members: &[&str], original: &str) -> String {
        let mut json = String::from("{");
        for member in kept_members {
            json.push_str(member);
            json.push(',');
        }
        json.push_str(&format!(
            r#""$ai_content_removal_reason":"event_too_large","$ai_event_bytes_before_removal":{}}}"#,
            original.len()
        ));
        json
    }

    fn tiny_keys(count: usize) -> String {
        (0..count)
            .map(|i| format!(r#""k{i:09}":1"#))
            .collect::<Vec<_>>()
            .join(",")
    }

    fn json_escape(code_unit: u16) -> String {
        format!("{}u{code_unit:04x}", '\\')
    }

    fn deep_array() -> String {
        format!("{}1{}", "[".repeat(1_000), "]".repeat(1_000))
    }

    #[rstest]
    #[case::text_input(
        format!(
            r#"{{"$ai_model":"gpt-test","$ai_input":"{}","$ai_input_tokens":10}}"#,
            "lorem ipsum ".repeat(500)
        ),
        vec![r#""$ai_model":"gpt-test""#.to_owned(), r#""$ai_input_tokens":10"#.to_owned()],
    )]
    #[case::nested_base64_image(
        format!(
            r#"{{"$ai_trace_id":"t-1","$ai_input":[{{"role":"user","content":[{{"type":"image_url","image_url":{{"url":"data:image/png;base64,{}"}}}}]}}]}}"#,
            "QUJDRA".repeat(1_000)
        ),
        vec![r#""$ai_trace_id":"t-1""#.to_owned()],
    )]
    #[case::escaped_and_repeated_heavy_keys(
        format!(
            r#"{{"{}ai_input":"a","$ai_input":"b","$ai_output":"c","$ai_output":"d","$ai_model":"m"}}"#,
            json_escape(0x24)
        ),
        vec![r#""$ai_model":"m""#.to_owned()],
    )]
    #[case::kept_keys_reescaped_and_whitespace_inside_values_kept(
        format!(
            r#"{{ "a\"b" : 1 , "ключ" : "значение" , "caf{}" : [ 1 , 2 ] , "$ai_tools" : [ ] }}"#,
            json_escape(0xe9)
        ),
        vec![r#""a\"b":1"#.to_owned(), r#""ключ":"значение""#.to_owned(), r#""café":[ 1 , 2 ]"#.to_owned()],
    )]
    #[case::nested_heavy_key_untouched(
        r#"{"$ai_input":"x","meta":{"$ai_input":"keep","$ai_output":[1]}}"#.to_owned(),
        vec![r#""meta":{"$ai_input":"keep","$ai_output":[1]}"#.to_owned()],
    )]
    #[case::huge_array_under_heavy_key(
        format!(
            r#"{{"$ai_output_choices":[{}],"$ai_model":"m"}}"#,
            (0..2_000).map(|i| i.to_string()).collect::<Vec<_>>().join(",")
        ),
        vec![r#""$ai_model":"m""#.to_owned()],
    )]
    #[case::client_sent_markers_replaced(
        format!(
            r#"{{"{}ai_content_removal_reason":"spoofed","$ai_input":"x","$ai_event_bytes_before_removal":1,"$ai_model":"m","$ai_content_removal_reason":"again"}}"#,
            json_escape(0x24)
        ),
        vec![r#""$ai_model":"m""#.to_owned()],
    )]
    #[case::nesting_past_serde_recursion_limit_is_copied_unparsed(
        format!(r#"{{"$ai_input":"x","deep":{}}}"#, deep_array()),
        vec![format!(r#""deep":{}"#, deep_array())],
    )]
    fn removes_top_level_heavy_properties(#[case] properties: String, #[case] kept: Vec<String>) {
        let Redaction::Redacted(redacted) = redact(CAP, &properties) else {
            panic!("expected Redacted");
        };

        let kept: Vec<&str> = kept.iter().map(String::as_str).collect();
        assert_eq!(redacted.get(), redacted_json(&kept, &properties));
    }

    #[rstest]
    #[case::heavy_key_first(format!(r#"{{"$ai_input":"x",{}}}"#, tiny_keys(100_000)))]
    #[case::heavy_key_last(format!(r#"{{{},"$ai_input":"x"}}"#, tiny_keys(100_000)))]
    fn many_tiny_kept_properties_over_the_cap_are_still_too_large(#[case] properties: String) {
        let redaction = redact(1_000_000, &properties);

        assert!(
            matches!(redaction, Redaction::StillTooLarge),
            "{redaction:?}"
        );
    }

    #[rstest]
    #[case::plain_key("notes")]
    #[case::key_that_grows_when_reescaped(r#"q\"q\"q"#)]
    fn result_exactly_at_the_cap_fits_and_one_byte_over_does_not(#[case] kept_key: &str) {
        let properties = format!(
            r#"{{"$ai_input":"x","{kept_key}":"{}"}}"#,
            "n".repeat(1_000)
        );
        let Redaction::Redacted(unbounded) = redact(u64::MAX, &properties) else {
            panic!("expected Redacted without a cap");
        };
        let exact = unbounded.get().len() as u64;

        let Redaction::Redacted(at_cap) = redact(exact, &properties) else {
            panic!("expected Redacted at the cap");
        };
        assert_eq!(at_cap.get(), unbounded.get());
        let one_over = redact(exact - 1, &properties);
        assert!(matches!(one_over, Redaction::StillTooLarge), "{one_over:?}");
    }

    #[rstest]
    #[case::empty_object("{}")]
    #[case::no_heavy_key(r#"{"$ai_model":"m","$ai_input_tokens":10}"#)]
    #[case::only_nested_heavy_key(r#"{"meta":{"$ai_input":"x"}}"#)]
    #[case::only_client_markers(
        r#"{"$ai_content_removal_reason":"x","$ai_event_bytes_before_removal":1}"#
    )]
    fn object_without_top_level_heavy_properties_has_nothing_to_remove(#[case] properties: &str) {
        let redaction = redact(CAP, properties);

        assert!(
            matches!(redaction, Redaction::NothingToRemove),
            "{redaction:?}"
        );
    }

    #[rstest]
    #[case::array("[1,2]".to_owned())]
    #[case::array_of_objects_with_heavy_keys(r#"[{"$ai_input":"x"}]"#.to_owned())]
    #[case::string(r#""x""#.to_owned())]
    #[case::null("null".to_owned())]
    #[case::lone_surrogate_key_fails_to_decode(format!(
        r#"{{"{}":1,"$ai_input":"x"}}"#,
        json_escape(0xd800)
    ))]
    fn input_that_is_not_a_decodable_object_is_not_an_object(#[case] properties: String) {
        let redaction = redact(CAP, &properties);

        assert!(matches!(redaction, Redaction::NotAnObject), "{redaction:?}");
    }
}
