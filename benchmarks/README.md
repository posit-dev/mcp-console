# First-evaluation benchmark

Run `uv run benchmarks/startup.py --help` for the current options.
Plain R and the `r-existing-*` variants use the installed library selected by `--r-library`, which defaults to the first entry in `.libPaths()`.
The harness creates any isolated R home in a temporary directory.
The `managed-default` variant uses Console's normal package preparation.
Timing stops at the public reply for both first and warm calls, without waiting for the recording journal.
The `r-disabled-existing` variant requires both builds to support `r.enabled`.

The [October 25, 2026 report](../docs/benchmarks/first-evaluation.md) and [raw samples](../docs/benchmarks/first-evaluation-samples.csv) describe the two builds listed in the report.
Use the [October checkout](https://github.com/posit-dev/mcp-console/tree/f4561e0f5bf89a9334202731889027a8495fb594) for the original harness and its matching test helpers.
