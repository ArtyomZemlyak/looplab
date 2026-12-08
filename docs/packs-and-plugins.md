# Packs and plugins

A pack installs versioned blade manifests and binds owner-configured runners.
The registry executes positive and negative fixtures before activation.
The authority pins the active manifests on each study revision and verifies
blocking receipts through the obligation path. Non-authority blades receive
a `TaskEnvelope` from the dispatcher for events, timers and manual invocations.

Use `importlib.metadata.entry_points(group="looplab.packs")` to inspect opt-in
installers. The `samokat-ut1` installer is available in the base wheel. Select and
load trusted installers explicitly at the composition root. The default local
service configures the built-in blade presets. Use
`ll ui --factory module:callable` to serve an installation returning a configured
`LocalRuntime`. Install that factory module in the service's Python environment.

The wheel exports adapter classes in groups such as `looplab.authority_store`,
`looplab.knowledge_store`, `looplab.knowledge_sync`, `looplab.artifact_store`,
`looplab.compute_backend`, `looplab.resource_allocator`, `looplab.isolation_provider`,
`looplab.agent_backend`, `looplab.wave_executor`, `looplab.event_sink`,
`looplab.publisher` and `looplab.blade_registry`. Construct them with the
appropriate database, credentials, connectors and deployment settings.
`looplab.blades` exposes blade descriptors. Executable YAML launcher manifests
can be discovered explicitly via `looplab.agent_backend_manifest`. Discovery reads
packaged data. Loading a Python entry point runs trusted code.

Use `ll port-test --help` for fixtures and port names. Built-in test adapters have
disposable fixtures. Provide a zero-argument factory for a custom test adapter.
PostgreSQL requires the `postgres` extra and a configured database. The reporting
PNG verifier requires the `reporting` extra.
