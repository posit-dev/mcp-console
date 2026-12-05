use super::SandboxSettings;
use serde_json::json;

/// Select the route after ordinary worker or preparation permissions have been
/// resolved. The native sandbox enforces that route and the proxy intersects
/// its own destination rules with the ceiling on every request.
pub(super) fn resolve(settings: &mut SandboxSettings) -> Result<(), String> {
    let Some(network) = settings
        .get("permission_ceiling")
        .and_then(|ceiling| ceiling.get("network"))
    else {
        return Ok(());
    };
    let filter_domains = network.get("domains").is_some();
    let deny_binding = network["deny_local_binding"] == true;
    let enabled = settings
        .get("network")
        .is_some_and(|value| value == "enabled");

    #[cfg(windows)]
    {
        if deny_binding {
            return Err(
                "sandbox permission ceiling: Windows MXC cannot prohibit socket binding".into(),
            );
        }
        if network["domains"]["allow_only"]
            .as_array()
            .is_some_and(Vec::is_empty)
        {
            settings.insert("network".into(), "restricted".into());
            // Keep any ordinary proxy for the native validator. MXC starts
            // the closed network without a proxy once the configuration passes.
            return Ok(());
        }
        if filter_domains && (enabled || settings.contains_key("proxy")) {
            return Err("sandbox permission ceiling: Windows MXC cannot enforce selective domain filtering with an enabled network or managed proxy".into());
        }
    }

    if filter_domains && enabled {
        settings.insert("network".into(), "restricted".into());
        // Ordinary direct networking permits all destinations and local
        // binding. Preserve that baseline for the independent ceiling matcher.
        settings.entry("proxy").or_insert_with(|| {
            json!({
                "enabled": true, "mode": "full", "enableSocks5": true, "enableSocks5Udp": false,
                "allowUpstreamProxy": false, "domains": {"*": "allow"},
                "unixSockets": null, "dangerouslyAllowAllUnixSockets": false,
                "allowLocalBinding": !deny_binding,
            })
        });
    }
    if let Some(proxy) = settings.get_mut("proxy") {
        if deny_binding {
            proxy["allowLocalBinding"] = false.into();
        }
        if filter_domains {
            if proxy["dangerouslyAllowAllUnixSockets"] == true
                || proxy["unixSockets"]
                    .as_object()
                    .is_some_and(|sockets| !sockets.is_empty())
            {
                return Err("sandbox permission ceiling: domain rules cannot be enforced with host Unix-socket proxy access".into());
            }
            // Upstream proxies can select destinations outside the filter.
            proxy["allowUpstreamProxy"] = false.into();
        }
    }
    Ok(())
}
