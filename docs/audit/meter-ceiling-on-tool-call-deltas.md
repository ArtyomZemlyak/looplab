# Meter ceiling for tool-call deltas

- **Slug:** `meter-ceiling-blind-to-tool-call-runaways`
- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

An armed `--delta-ceiling` now counts each choice delta carrying content, reasoning, a tool-call
function name or arguments, or their legacy `function_call` equivalents. A choice delta containing both
text and tool-call data counts once. The meter forwards the threshold frame, closes the upstream
stream, and sends the existing truncated completion and usage frames. If the threshold lands mid-call,
the truncated response carries the argument prefix as received. Consumers should check the
truncation marker before parsing or acting on that prefix.

The ledger still exposes the text and tool-call counts independently. The default ceiling is disabled.
The historical threshold came from text-only campaign data. Arm parity under the combined count
still requires campaign measurements.

RESULT 2026-12-02: commit=8600d90e6 tests=12/12 scope=CPU loopback HTTP coverage for text, reasoning, modern and legacy tool-call runaways, a mixed stream, pricing and usage on cut streams, and a complete legacy function call below the ceiling.
