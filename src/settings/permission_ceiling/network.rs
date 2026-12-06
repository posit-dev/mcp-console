use super::SandboxSettings;

pub(crate) enum NetworkRoute {
    Configured,
    Closed,
}

impl NetworkRoute {
    /// Closing egress removes the proxy. Check its ordinary rules while
    /// discovery can still report a fixed conflict before starting preparation.
    pub(crate) fn for_settings(settings: &SandboxSettings) -> Result<Self, &'static str> {
        if settings
            .get(super::POLICY)
            .and_then(|policy| policy.get("network"))
            .is_none()
        {
            return Ok(Self::Configured);
        }
        if let Some(proxy) = settings.get("proxy") {
            if proxy["allowUpstreamProxy"] == true {
                return Err(
                    "sandbox permission ceiling: domain rules cannot be enforced with an upstream proxy",
                );
            }
            if proxy["dangerouslyAllowAllUnixSockets"] == true
                || proxy["unixSockets"]
                    .as_object()
                    .is_some_and(|entries| entries.values().any(|v| v == "allow"))
            {
                return Err(
                    "sandbox permission ceiling: domain rules cannot be enforced with host Unix-socket proxy access",
                );
            }
            if proxy["domains"]
                .as_object()
                .into_iter()
                .flatten()
                .any(|(host, permission)| !valid_proxy_pattern(host, permission == "allow"))
            {
                return Err(
                    "sandbox permission ceiling: cannot validate the configured proxy domain rules before closing the network",
                );
            }
        }
        Ok(Self::Closed)
    }

    pub(super) fn apply(self, settings: &mut SandboxSettings) {
        if matches!(self, Self::Closed) {
            settings.remove("proxy");
            settings.insert("network".into(), "restricted".into());
        }
    }
}

fn valid_proxy_pattern(value: &str, allow: bool) -> bool {
    let value = value.trim();
    if value == "*" {
        return allow;
    }
    if (!value.starts_with('[') || value.contains(':')) && crate::settings::is_ip_literal(value) {
        return true;
    }
    let value = value.trim_end_matches('.');
    let name = value
        .strip_prefix("**.")
        .or_else(|| value.strip_prefix("*."))
        .unwrap_or(value);
    name.len() <= 253
        && name
            .rsplit('.')
            .next()
            .is_some_and(|last| last.starts_with(|c: char| c.is_ascii_alphabetic()))
        && name.split('.').all(|label| {
            !label.is_empty()
                && label.len() <= 63
                && !label.starts_with('-')
                && !label.ends_with('-')
                && label
                    .bytes()
                    .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-')
        })
}
