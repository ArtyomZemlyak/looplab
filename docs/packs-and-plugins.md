# Packs and plugins

A pack installs versioned blade manifests, registers any domain JSON schemas on
the runtime's `SchemaReadbackVerifier`, and binds owner-configured runners. The
registry executes positive and negative selftest fixtures before activation. The
authority pins active manifests on each study revision and verifies blocking
receipts through the obligation path. Non-authority blades receive a
`TaskEnvelope` from the dispatcher for events, cron timers, and manual
invocations (`ll pipeline run`).

Use `importlib.metadata.entry_points(group="looplab.packs")` to register and
discover external domain packs (`install(runtime)`), and
`importlib.metadata.entry_points(group="looplab.skills")` to expose pack-bundled
`SKILL.md` playbooks in `ll guide --skills` and `ll guide --json`. Project-local
skills placed under `<workspace>/.looplab/skills/<skill-id>/SKILL.md` are
discovered automatically without installing a Python wheel.

The default `ll serve` / `ll ui` service installs the built-in module packs
(`memory`, `novelty`, `preflight`, `trust`, `upstream`, `publish`, `review`) and
wires built-in verifiers for `HUMAN_APPROVAL`, `KERNEL_RECOMPUTE`,
`SCHEMA_READBACK`, and `WAVE_MANIFEST`. Use `ll ui --factory module:callable`
(or `ll serve --factory module:callable` for headless mode) to serve an external
domain composition returning a configured `LocalRuntime`.

The wheel exports adapter classes in groups `looplab.authority_store`,
`looplab.knowledge_store`, `looplab.knowledge_sync`, `looplab.artifact_store`,
`looplab.compute_backend`, `looplab.resource_allocator`,
`looplab.isolation_provider`, `looplab.agent_backend`, `looplab.wave_executor`,
`looplab.event_sink`, `looplab.publisher`, `looplab.blade_registry`, and
`looplab.blades`. Declarative YAML launcher manifests are discovered safely
without importing Python code via `looplab.agent_backend_manifest` or
`--agent-registry /path/to/backends.yaml`.

Use `ll port-test --help` for built-in port conformance suites (for example,
`ll port-test authority sqlite`). PostgreSQL requires the `postgres` extra and a
reachable PostgreSQL database. The 300-DPI PNG diagram verifier requires the
`reporting` extra (`Pillow`).
