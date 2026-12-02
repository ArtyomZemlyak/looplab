# Audit protocol: MiniOneRec full-wave sidecar parity and OPEN-88 closure

- **Slug:** `minionerec-wave-sidecar-and-open88-acceptance`
- **Priority:** `P0`
- **Origin:** Three-wave mega-analysis (`4x Codex + 2x Kimi` L1 -> `2x Kimi` L2 -> `Carbon 4 High` L3) comparing the live MiniOneRec R&D stack against `looplab` at `69fa0f0ae`, documented in [doc 88](../88-minionerec-stack-vs-looplab-mega-analysis-and-open-2026-12-02.md).
- **Status:** CPU code & cross-shard acceptance closed (`20 / 20` packages `OPEN-88-01 .. OPEN-88-20` verified on CPU with `CUDA_VISIBLE_DEVICES=""` on `2026-12-02`); external operational testbeds (agreed `Live-4GPU` idle-window pilot, live `Slurm/Kubernetes` schedulers, remote `S3` flush, live CLI sessions, and live `Confluence`) remain explicitly separated from CPU fixtures and are not claimed here.

## Problem

Влитые в ноябре–декабре пакеты `OPEN-86`, `doc 87` и `69fa0f0ae` (`looplab wrap`, `PerDeviceGpuAllocator`, `Composite Gate`, `StdlibMcpServer`, `ClientActions.retire_rejected`, `BinaryCAS`, `ProtocolEpochLedger`, `EvaluationContract`) закрыли базовый одношаговый сайдкар и семантическую аттестацию нативных узлов, но ещё не позволяют безопасно делегировать полный двухрукавный цикл `UT1` одному контуру LoopLab. На POSIX гибель CLI-владельца закрывает файловые замки GPU при живых отсоединившихся DDP-рангах; вложенные группы `2+2` и rendezvous-порты не резервируются атомарно; `Stage-DAG` ждёт завершения целого слоя и не имеет конвертов CPU/RAM/tmpfs; телеметрия обрывается после `4 096` тиков без live-лога и `attempt-abort`; квитанции по-канального CPU Activity Gate, `consolidated` PyTorch `fullstate`, выбор `cluster_bootstrap` в `Composite Gate`, исправление мутабельного `hardlink_readonly`, подключение `BinaryCAS`/`ProtocolEpochLedger`, расширение `EvaluationContract` на внешние попытки и идемпотентный `Publication Outbox` требуют кодовой интеграции без раздувания ядра.

## Required acceptance evidence

1. Все 18 кодовых пакетов `P0/P1` (`OPEN-88-01 .. OPEN-88-18` из [doc 88](../88-minionerec-stack-vs-looplab-mega-analysis-and-open-2026-12-02.md)) закрыты и верифицированы на CPU (`CUDA_VISIBLE_DEVICES=""`) собственными позитивными и fault-injection тестами `pytest` при полном сохранении доменной нейтральности ядра (проектные пробы активности, скореры, рендерер `Reporting v3.2` и клиент Confluence остаются внешними адаптерами).
2. Многостадийный CPU-бенчмарк волны (`OPEN-88-20`) проходит все 6 сценариев инъекции отказов (`dead_cli_owner`, `failed_5th_scorer`, `midrun_5750_abort`, `fuse_stall`, `partial_confluence_put`, `missed_agent_wakeup`) с нулём дублирующих `fit`, освобождением GPU-аренды до старта CPU-bootstrap/публикации и повтором ровно одной упавшей стадии скоринга.
3. Эксплуатационное закрытие полного контура фиксируется отдельно и не подменяется CPU-фикстурами: для `OPEN-88-01/02/03/05/07/20` указывается граница `CPU-verified` vs согласованный `Live-4GPU` пилот в `idle window`, а для `OPEN-88-10/16/19` — внешние клиенты, Confluence и `Slurm/Kubernetes`.

## Round 1 CPU progress (2026-12-02)

- **Closed in CPU code (`OPEN-88-01 .. OPEN-88-18`):** merged `SHARD-R1-01 .. SHARD-R1-06` + `KIMI-R1-A` + `KIMI-R1-B` + `Carbon 4 High` cross-shard integration (`EvaluationContract` wired end-to-end across `wrap`, `ingest`, `Stage-DAG`, and `compare_attempts`; pre-spawn `authority_epoch` fence before child launch; `enqueue_prepared_step -> dispatch_next_on_release` preservation of `gpu_groups`, `rendezvous_ports`, `source_roots`, and `external_score`; `looplab doctor` CLI defaulting to `--await-external-ack`; `decision_power` / `TOST` wired into `Composite Gate` and task `fidelity_policy` wired into `ProxyScorer`; 4-layer memory publisher; `core/` purity and `attempt-abort` CLI reference contracts).

## Round 2 CPU closure and external operational boundary (2026-12-02)

- **Closed in CPU code (`OPEN-88-19` and `OPEN-88-20` — completing `20 / 20` `OPEN-88-01 .. OPEN-88-20`):** merged `SHARD-R2-01` + `SHARD-R2-02` + `KIMI-R2` + `Carbon 4 High` final hardening:
  - `OPEN-88-19`: domain-neutral `validate_wave_manifest` in `looplab/harness/rulepacks.py` (unique principals/sessions, independent arbiter, auditor model-family diversity, empty CUDA mask, intact tool-meter stream, full contradiction coverage with evidence refs, fail-closed unsigned/signed schema checks, and optional binding into `record_cpu_panel_receipt`) plus stdlib `ClusterBackend` protocol (`SlurmBackend` and `KubernetesBackend`) in `looplab/runtime/cluster.py` (pre-submit SQLite intent journal, nested/container GPU-lease rejection across `CUDA/NVIDIA/ROCR/HIP_VISIBLE_DEVICES` and `LOOPLAB_*`, explicit `UNKNOWN` on both `OSError` and `subprocess.SubprocessError` transport failures, and K8s UID + complete gang-admission verification while keeping `ClusterSandbox` 100% backward-compatible).
  - `OPEN-88-20`: paired two-arm multi-stage CPU wave benchmark `run_wave_topology_benchmark` in `looplab/harness/sidecar_benchmark.py` and `tests/test_realistic_wave_benchmark.py` driving all 6 required fault injections (`dead_cli_owner`, `failed_5th_scorer`, `midrun_5750_abort`, `fuse_stall`, `partial_confluence_put`, `missed_agent_wakeup`) in alternating order with `0` duplicate fits, reuse of 2 fits + 9 sibling scorers on single-scorer failure, accurate post-`SIGKILL` cost accounting (`6.75` simulated GPU-h saved), and verified release of all 4 simulated GPUs before the 60 CPU bootstraps, archive durability check, and 3-page `PublicationOutbox` delivery.
- **Explicit operational boundary (not claimed by CPU acceptance):** agreed `Live-4GPU` idle-window pilot (`OPEN-88-01/02/03/05/07/20`), real `Slurm/Kubernetes` cluster controllers (`OPEN-88-19`), provider-side remote `S3` flush (`OPEN-88-08`), live external agent CLIs (`OPEN-88-10`), and live `Confluence` server (`OPEN-88-16`) remain external deployment gates outside CPU `pytest`.

## Recording closure

Append one dated line per verified acceptance wave (`RESULT <date>: commit=<sha> tests=<passed>/<total> scope=<summary>`) once `OPEN-88-01 .. OPEN-88-20` are closed on CPU.

RESULT 2026-12-02: commit=dca488621 tests=20/20 scope=CPU closure of OPEN-88-01..20 (R1+R2 code, 6-fault wave benchmark, and full offline pytest green; Live-4GPU/Slurm-K8s/S3/Confluence operational pilots tracked separately)
