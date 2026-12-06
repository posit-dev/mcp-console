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

// Ordinary configuration has already rejected ports and URLs. Closing the
// proxy skips DomainPatternSet::new in the pinned runner, so retain its syntax
// checks here. No wildcard matching or DNS-label restrictions are needed.
fn valid_proxy_pattern(pattern: &str, allow: bool) -> bool {
    let pattern = pattern.trim();
    if pattern.contains([':', '%', '[', ']']) {
        // Native brackets are reserved for IPv6 literals.
        return pattern.contains(':') && crate::settings::is_ip_literal(pattern);
    }
    let name = pattern
        .strip_prefix("**.")
        .or_else(|| pattern.strip_prefix("*."))
        .unwrap_or(pattern)
        .trim_end_matches('.');
    !name.is_empty()
        && !name.contains("**")
        && !pattern.contains(['{', '}', '\\', '/'])
        && !pattern.chars().any(char::is_whitespace)
        // **.* includes the apex "*"; *.* includes only its subdomains.
        && (allow || name != "*" || pattern.starts_with("*."))
}
