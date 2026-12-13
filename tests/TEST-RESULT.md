# v3.1.0 release acceptance

Date: 2026-12-14

## Local verification

- Full package and repository validator: passed.
- Portable unit suites: 37 tests passed; 1 loopback socket test skipped because this runner restricts local socket binding; 0 failures.
- Pipeline self-test: passed with synthetic audio in a temporary directory.
- BaaS JavaScript syntax and tests: passed; 3 tests passed.
- Git whitespace check: passed.

## Evidence boundary

The self-test and automated suites use synthetic fixtures. No real generation request, production media, or production API credential was used in this acceptance run. These results verify repository behavior and do not claim a real production run or production volume.

The Windows installer smoke test and staged PyInstaller verification are wired into the Windows CI job. They were not executed on this macOS runner.
