use super::SandboxSettings;
use serde_json::json;

/// How the ceiling changes the ordinary network route for this launch.
pub(crate) enum NetworkRoute {
    Configured,
    FilterThroughProxy,
    #[cfg(windows)]
    Closed,
}

impl NetworkRoute {
    pub(crate) fn for_settings(settings: &SandboxSettings) -> Result<Self, &'static str> {
        let Some(network) = settings
            .get("permission_ceiling")
            .and_then(|ceiling| ceiling.get("network"))
        else {
            return Ok(Self::Configured);
        };

        #[cfg(windows)]
        {
            if network["deny_local_binding"] == true {
                return Err(
                    "sandbox permission ceiling: Windows MXC cannot prohibit socket binding",
                );
            }
            if network["domains"]["allow_only"]
                .as_array()
                .is_some_and(Vec::is_empty)
            {
                return Ok(Self::Closed);
            }
        }
        if network.get("domains").is_none() {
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
                    .is_some_and(|sockets| !sockets.is_empty())
            {
                return Err(
                    "sandbox permission ceiling: domain rules cannot be enforced with host Unix-socket proxy access",
                );
            }
        }
        let enabled = settings
            .get("network")
            .is_some_and(|value| value == "enabled");
        #[cfg(windows)]
        if enabled || settings.contains_key("proxy") {
            return Err(
                "sandbox permission ceiling: Windows MXC cannot enforce selective domain filtering with an enabled network or managed proxy",
            );
        }
        Ok(if enabled {
            Self::FilterThroughProxy
        } else {
            Self::Configured
        })
    }

    pub(super) fn apply(self, settings: &mut SandboxSettings) {
        match self {
            Self::Configured => {}
            #[cfg(windows)]
            Self::Closed => {
                // The runner validates the ordinary proxy, then closes the
                // network without starting it.
                settings.insert("network".into(), "restricted".into());
            }
            Self::FilterThroughProxy => {
                settings.insert("network".into(), "restricted".into());
                // Direct access permitted private destinations too. The proxy
                // preserves that baseline and applies the independent domain
                // filter. The native sandbox enforces bind/listen separately.
                settings.entry("proxy").or_insert_with(|| json!({
                    "enabled": true, "mode": "full", "enableSocks5": true, "enableSocks5Udp": false,
                    "allowUpstreamProxy": false, "domains": {"*": "allow"},
                    "unixSockets": null, "dangerouslyAllowAllUnixSockets": false,
                    "allowLocalBinding": true,
                }));
            }
        }
    }
}
