pub mod theme;

pub fn badge_text(value: serde_json::Value) -> Option<String> {
    let value = if value.is_object() {
        value["value"].clone()
    } else {
        value
    };
    let text = match value {
        serde_json::Value::Number(n) if n.as_f64() == Some(0.) => return None,
        serde_json::Value::Number(n) if n.as_f64().is_some_and(|n| n > 99.) => "99+".into(),
        serde_json::Value::Number(n) => n.to_string(),
        serde_json::Value::String(s) => s.trim().to_owned(),
        _ => return None,
    };
    let text: String = text.chars().take(4).collect();
    (!text.is_empty()).then_some(text)
}
