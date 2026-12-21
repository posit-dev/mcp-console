# First-evaluation benchmark, October 25, 2026

Use the [October checkout](https://github.com/posit-dev/mcp-console/tree/f4561e0f5bf89a9334202731889027a8495fb594) to reproduce the [report](../docs/benchmarks/first-evaluation.md).
It includes the versions of the test helpers used to collect the [raw samples](../docs/benchmarks/first-evaluation-samples.csv).

Do not run `startup.py` against the current test helpers.
The harness passes the installed R library or `--r-library` to a helper that now expects a temporary directory.
When reticulate is installed in R's system library, the helper can create an `R` directory inside that library path and fail on the next sample.
