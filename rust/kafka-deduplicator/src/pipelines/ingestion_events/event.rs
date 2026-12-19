use std::borrow::Cow;
use std::fmt;

use common_types::util::empty_string_uuid_is_none;
use common_types::{EventWithLibraryInfo, LibraryInfo, RawEvent};
use serde::de::{self, DeserializeSeed, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer};
use serde_json::value::RawValue;
use serde_json::Value;
use uuid::Uuid;

const MAX_DEPTH: usize = 128;
const TOP_LEVEL_FIELD_DEPTH: usize = 2;

#[derive(Debug)]
pub struct IngestionEvent {
    pub raw: RawEvent,
    properties: Option<Box<RawValue>>,
    library_info: Option<LibraryInfo>,
}

#[derive(Deserialize)]
struct WireEvent<'a> {
    #[serde(alias = "$token", alias = "api_key")]
    token: Option<String>,
    #[serde(alias = "$distinct_id")]
    distinct_id: Option<Value>,
    #[serde(default, deserialize_with = "empty_string_uuid_is_none")]
    uuid: Option<Uuid>,
    event: String,
    #[serde(borrow, default, deserialize_with = "present")]
    properties: Option<&'a RawValue>,
    timestamp: Option<String>,
    #[serde(rename = "offset")]
    _offset: Option<i64>,
    #[serde(rename = "$set", borrow)]
    set: Option<&'a RawValue>,
    #[serde(rename = "$set_once", borrow)]
    set_once: Option<&'a RawValue>,
}

fn present<'de, D: Deserializer<'de>>(deserializer: D) -> Result<Option<&'de RawValue>, D::Error> {
    <&RawValue>::deserialize(deserializer).map(Some)
}

impl IngestionEvent {
    pub fn parse(data: &str) -> serde_json::Result<Self> {
        let wire: WireEvent = serde_json::from_str(data)?;
        for map in [wire.set, wire.set_once].into_iter().flatten() {
            scan_object(map)?;
        }
        let raw = RawEvent {
            token: wire.token,
            distinct_id: wire.distinct_id,
            uuid: wire.uuid,
            event: wire.event,
            timestamp: wire.timestamp,
            ..Default::default()
        };
        Self::with_properties(raw, wire.properties.map(ToOwned::to_owned))
    }

    pub fn with_properties(
        raw: RawEvent,
        properties: Option<Box<RawValue>>,
    ) -> serde_json::Result<Self> {
        let library_info = match &properties {
            Some(properties) => scan_object(properties)?,
            None => None,
        };
        Ok(Self {
            raw,
            properties,
            library_info,
        })
    }

    pub fn properties_json(&self) -> &str {
        self.properties.as_deref().map_or("{}", RawValue::get)
    }

    pub fn to_raw_event(&self) -> serde_json::Result<RawEvent> {
        Ok(RawEvent {
            properties: serde_json::from_str(self.properties_json())?,
            ..self.raw.clone()
        })
    }
}

impl EventWithLibraryInfo for IngestionEvent {
    fn extract_library_info(&self) -> Option<LibraryInfo> {
        self.library_info.clone()
    }
}

fn scan_object(json: &RawValue) -> serde_json::Result<Option<LibraryInfo>> {
    let mut deserializer = serde_json::Deserializer::from_str(json.get());
    let scan = deserializer.deserialize_map(TopLevel)?;
    deserializer.end()?;
    Ok(scan.name.map(|name| LibraryInfo {
        name,
        version: scan.version,
    }))
}

#[derive(Default)]
struct LibraryScan {
    name: Option<String>,
    version: Option<String>,
}

struct TopLevel;

impl<'de> Visitor<'de> for TopLevel {
    type Value = LibraryScan;

    fn expecting(&self, formatter: &mut fmt::Formatter) -> fmt::Result {
        formatter.write_str("a map")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<LibraryScan, A::Error> {
        let mut scan = LibraryScan::default();
        while let Some(key) = map.next_key::<Cow<str>>()? {
            let slot = match key.as_ref() {
                "$lib" => &mut scan.name,
                "$lib_version" => &mut scan.version,
                _ => {
                    map.next_value_seed(Nested {
                        depth: TOP_LEVEL_FIELD_DEPTH,
                        keep_string: false,
                    })?;
                    continue;
                }
            };
            *slot = map.next_value_seed(Nested {
                depth: TOP_LEVEL_FIELD_DEPTH,
                keep_string: true,
            })?;
        }
        Ok(scan)
    }
}

struct Nested {
    depth: usize,
    keep_string: bool,
}

impl Nested {
    fn child(&self) -> Result<Self, serde_json::Error> {
        if self.depth + 1 >= MAX_DEPTH {
            return Err(de::Error::custom("recursion limit exceeded"));
        }
        Ok(Self {
            depth: self.depth + 1,
            keep_string: false,
        })
    }
}

impl<'de> DeserializeSeed<'de> for Nested {
    type Value = Option<String>;

    fn deserialize<D: Deserializer<'de>>(self, deserializer: D) -> Result<Self::Value, D::Error> {
        deserializer.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Nested {
    type Value = Option<String>;

    fn expecting(&self, formatter: &mut fmt::Formatter) -> fmt::Result {
        formatter.write_str("any JSON value")
    }

    fn visit_bool<E>(self, _: bool) -> Result<Self::Value, E> {
        Ok(None)
    }

    fn visit_i64<E>(self, _: i64) -> Result<Self::Value, E> {
        Ok(None)
    }

    fn visit_u64<E>(self, _: u64) -> Result<Self::Value, E> {
        Ok(None)
    }

    fn visit_f64<E>(self, _: f64) -> Result<Self::Value, E> {
        Ok(None)
    }

    fn visit_str<E>(self, value: &str) -> Result<Self::Value, E> {
        Ok(self.keep_string.then(|| value.to_owned()))
    }

    fn visit_unit<E>(self) -> Result<Self::Value, E> {
        Ok(None)
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
        let child = self.child().map_err(de::Error::custom)?;
        while seq
            .next_element_seed(Nested {
                depth: child.depth,
                keep_string: false,
            })?
            .is_some()
        {}
        Ok(None)
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
        let child = self.child().map_err(de::Error::custom)?;
        while map.next_key::<IgnoredAny>()?.is_some() {
            map.next_value_seed(Nested {
                depth: child.depth,
                keep_string: false,
            })?;
        }
        Ok(None)
    }
}

#[cfg(test)]
impl From<RawEvent> for IngestionEvent {
    fn from(event: RawEvent) -> Self {
        Self::parse(&serde_json::to_string(&event).unwrap()).unwrap()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn nested(depth: usize) -> String {
        format!("{}1{}", "[".repeat(depth), "]".repeat(depth))
    }

    #[test]
    fn accepts_and_reads_events_exactly_like_raw_event() {
        let cases = [
            r#"{"event":"e"}"#.to_owned(),
            r#"{"event":"e","properties":{}}"#.to_owned(),
            r#"{"event":"e","properties":null}"#.to_owned(),
            r#"{"event":"e","properties":[1]}"#.to_owned(),
            r#"{"event":"e","properties":{"$lib":"web","$lib_version":"1.0"}}"#.to_owned(),
            r#"{"event":"e","properties":{"$lib":"a","$lib":"b"}}"#.to_owned(),
            r#"{"event":"e","properties":{"\u0024lib":"escaped"}}"#.to_owned(),
            r#"{"event":"e","properties":{"$lib":5,"$lib_version":"1.0"}}"#.to_owned(),
            r#"{"event":"e","properties":{"a":1e400}}"#.to_owned(),
            r#"{"event":"e","properties":{"a":"\ud800"}}"#.to_owned(),
            r#"{"event":"e","$set":5}"#.to_owned(),
            r#"{"event":"e","$set":null,"$set_once":{"a":1}}"#.to_owned(),
            r#"{"event":"e","$set_once":{"a":1e400}}"#.to_owned(),
            r#"{"event":"e","offset":"1"}"#.to_owned(),
            format!(r#"{{"event":"e","properties":{{"a":{}}}}}"#, nested(125)),
            format!(r#"{{"event":"e","properties":{{"a":{}}}}}"#, nested(126)),
            format!(r#"{{"event":"e","$set":{{"a":{}}}}}"#, nested(126)),
        ];
        for case in cases {
            let expected = serde_json::from_str::<RawEvent>(&case);
            let actual = IngestionEvent::parse(&case);
            assert_eq!(expected.is_ok(), actual.is_ok(), "{case}");
            if let (Ok(expected), Ok(actual)) = (expected, actual) {
                assert_eq!(
                    expected.extract_library_info(),
                    actual.extract_library_info(),
                    "{case}"
                );
                assert_eq!(
                    expected.properties,
                    actual.to_raw_event().unwrap().properties,
                    "{case}"
                );
            }
        }
    }
}
