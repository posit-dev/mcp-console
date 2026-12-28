"""Local and pull request profiles use the cases' declared execution modes."""

# Keep exact case selectors so new cases do not grow the ordinary local gate.
SMOKE = (
    # MCP and CLI admission, including the canonical tools/list snapshot.
    "client_server/server/test_tools::initializes_and_lists_tools",
    "client_server/server/test_tools::invalid_send_has_no_external_effects",
    "cli/interface/test_help::help",
    "cli/interface/test_warmup::checks_all_languages",
    "cli/interface/test_configure_warmup::starts_one_detached_warmup_with_the_selected_launch",
    "cli/test_local_host::removed_provider_commands_are_unavailable",
    "cli/test_config_overrides::layers_project_then_cli_in_order",
    "cli/test_documentation::preparation_defaults_match_public_configuration",
    "cli/test_documentation::current_companion_links_match_pin",
    # Real runtimes, persistent state, and mixed-language recording with a plot.
    "client_server/r/test_runtime::rejects_incomplete_and_invalid_source",
    "client_server/python/test_runtime::evaluates_cells_in_persistent_reticulate_state",
    "client_server/sql/test_catalog::evaluates_queries_in_a_persistent_catalog",
    "client_server/recording/test_markdown::records_real_mixed_language_session",
    # Interactive input and interruption, in direct and sandboxed execution.
    "client_server/r/test_stdin::routes_idle_and_timed_out_stdin",
    "client_server/lifecycle/test_interrupts::interrupts_running_worker_with_sigint",
    # Cross-platform native filesystem and network policy through the CLI.
    "cli/sandbox/test_writable_roots::writable_roots_augment_default_permissions",
    "cli/sandbox/test_execution::denies_network_access",
)

# Cover the complete CLI, both internal boundaries, process ownership and
# sandbox policy on each PR. Include new cases in these directories by default.
PR_TREES = (
    "cli/",
    "server_relay/",
    "relay_worker/",
    "client_server/input/",
    "client_server/lifecycle/",
    "client_server/output/",
    "client_server/protocol/",
    "client_server/sandbox/",
)

# Sample the more expensive runtime, preparation and integration matrices.
PR = (
    *SMOKE,
    "client_server/server/test_tools",
    "client_server/server/test_runtime_switches",
    "client_server/server/test_protocol",
    "client_server/server/test_sessions",
    "client_server/server/test_demand_startup::r_defers_python_and_sql_until_use",
    "client_server/server/test_phase_status",
    "client_server/requirements/test_resolution_policy",
    "client_server/requirements/test_trust_boundary",
    "client_server/requirements/test_custom_workers",
    "client_server/requirements/test_r::prepares_and_uses_cran_packages",
    "client_server/requirements/test_python::declares_imports_and_uses_python_packages",
    "client_server/requirements/test_r_automatic::interrupts_automatic_r_resolver_and_preserves_worker",
    "client_server/requirements/test_python_automatic_lifecycle::interrupts_automatic_python_resolver_and_preserves_worker",
    "client_server/requirements/test_python_automatic_lifecycle::interrupts_no_r_automatic_python_resolver_and_preserves_worker",
    "client_server/python/test_bridge",
    "client_server/python/test_images",
    "client_server/python/test_selection",
    "client_server/python/test_startup",
    "client_server/python/test_lifecycle",
    "client_server/python/test_namespace",
    "client_server/python/test_peer_runtime::python_contract_with_and_without_r",
    "client_server/python/test_peer_runtime::late_bridge_preserves_python_runtime",
    "client_server/python/test_activation::rejects_replacement_of_loaded_distribution",
    "client_server/python/test_environment::prints_requirements_with_host_uv_cache",
    "client_server/python/test_without_r::standard_library_environment_supports_python_and_sql",
    "client_server/python/test_without_r::retains_automatic_additions_after_import_errors",
    "client_server/r/test_runtime",
    "client_server/r/test_plots",
    "client_server/sql/test_configuration",
    "client_server/sql/test_catalog::restart_adds_r_and_duckdb_requirements",
    "client_server/sql/test_without_r::interrupt_preserves_sql_and_python_state",
    "client_server/sql/test_without_r::catalog_and_private_storage_follow_worker_lifetime",
    "client_server/sql/test_connections::routes_sql_cells_to_a_selected_python_dbapi_connection",
    "client_server/sql/test_startup::r_startup_interrupt_preserves_transaction_without_replay",
    "client_server/sql/test_startup::python_startup_preserves_identity_transactions_and_captured_restart",
    "client_server/integrations/test_control",
    "client_server/integrations/test_control_tools",
    "client_server/integrations/test_python_protocol",
    "client_server/integrations/test_python::callable_preserves_mixed_language_state",
    "client_server/recording/test_journal::selects_existing_project_or_home_recording_directory",
    "client_server/recording/test_journal::rejects_non_utf8_home_recording_path",
    "client_server/recording/test_markdown",
    "client_server/recording/test_pending_source",
    "client_server/recording/test_sources",
    "client_server/recording/test_stalled_writer::stalled_directory_allows_evaluation_and_shutdown",
    "client_server/recording/test_stalled_writer::late_directory_cannot_revive_recording",
)

# Allocation ceilings and repeated overlap retain their original workloads.
# Short cases exercise the functional boundaries in --full; scale is explicit.
STRESS = (
    "client_server/requirements/test_actions::inspection_completes_under_repeated_overlap",
    "client_server/output/test_recovery::cancelled_control_recovery_keeps_bounded_allocations",
    "client_server/output/test_recovery::recovered_silent_cells_keep_bounded_allocations",
    "client_server/output/test_recovery::recovered_image_omissions_keep_bounded_state",
)
