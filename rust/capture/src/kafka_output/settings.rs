pub const ARMING_VAR: &str = "CAPTURE_ANALYTICS_KAFKA_EMERGENCY_FALLBACK";
pub const ARMING_VALUE: &str = "FALLBACK-TO-BACKUP-KAFKA-NOW";
pub const CHECK_VAR: &str = "CAPTURE_ANALYTICS_KAFKA_EMERGENCY_FALLBACK_CHECK";
pub const FALLBACK_BROKERS_VAR: &str = "KAFKA_FALLBACK_PRODUCER_METADATA_BROKER_LIST";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum CheckMode {
    Warn,
    Strict,
}

/// Any other value refuses boot, so a typo is a crashloop an operator sees,
/// not a switch they think happened.
pub(super) fn parse_arming(raw: Option<&str>) -> anyhow::Result<bool> {
    match raw {
        None | Some("") => Ok(false),
        Some(ARMING_VALUE) => Ok(true),
        Some(other) => anyhow::bail!(
            "invalid {ARMING_VAR}={other:?}: leave it unset or empty for normal operation, \
             or set it to exactly {ARMING_VALUE:?} to publish to the fallback cluster"
        ),
    }
}

pub(super) fn parse_check(raw: Option<&str>) -> anyhow::Result<CheckMode> {
    match raw {
        None | Some("") | Some("warn") => Ok(CheckMode::Warn),
        Some("strict") => Ok(CheckMode::Strict),
        Some(other) => {
            anyhow::bail!(
                "invalid {CHECK_VAR}={other:?}: expected \"warn\" (default) or \"strict\""
            )
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rstest::rstest;

    #[rstest]
    #[case::unset(None, false)]
    #[case::empty(Some(""), false)]
    #[case::sentinel(Some(ARMING_VALUE), true)]
    fn arming_accepts_only_unset_empty_or_the_sentinel(
        #[case] raw: Option<&str>,
        #[case] armed: bool,
    ) {
        assert_eq!(parse_arming(raw).unwrap(), armed);
    }

    #[rstest]
    #[case("1")]
    #[case("true")]
    #[case("yes")]
    #[case(" ")]
    #[case(" FALLBACK-TO-BACKUP-KAFKA-NOW")]
    #[case("FALLBACK-TO-BACKUP-KAFKA-NOW\n")]
    #[case("fallback-to-backup-kafka-now")]
    #[case("FALLBACK-TO-BACKUP-KAFKA")]
    fn any_other_arming_value_refuses_boot(#[case] raw: &str) {
        let err = parse_arming(Some(raw)).unwrap_err().to_string();

        assert!(err.contains(ARMING_VAR), "{err}");
        assert!(err.contains(ARMING_VALUE), "{err}");
    }

    #[rstest]
    #[case(None, CheckMode::Warn)]
    #[case(Some(""), CheckMode::Warn)]
    #[case(Some("warn"), CheckMode::Warn)]
    #[case(Some("strict"), CheckMode::Strict)]
    fn check_mode_defaults_to_warn(#[case] raw: Option<&str>, #[case] mode: CheckMode) {
        assert_eq!(parse_check(raw).unwrap(), mode);
    }

    #[test]
    fn unknown_check_mode_refuses_boot() {
        let err = parse_check(Some("STRICT")).unwrap_err().to_string();
        assert!(err.contains(CHECK_VAR), "{err}");
    }
}
