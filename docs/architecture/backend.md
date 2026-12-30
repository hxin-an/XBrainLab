# Backend architecture

最後更新：`2026-12-20`

這份文件說明目前 source 的 backend 邊界與責任，不是功能清單、歷史改造紀錄或本次施工的
驗收紀錄。可對外宣稱的產品能力以 [current.md](../current.md) 為準；正在施工的範圍、
next step 與 stop condition 以 [planning/now.md](../planning/now.md) 為準；exact-source
evidence、CI 與手測的含義以 [validation README](../validation/README.md) 為準。

## Boundary in short

```text
Desktop UI / Local Assistant / approved scripts
                 |
          typed Command and query API
                 |
 ApplicationService: admission, command envelope, lifecycle, publication
                 |
 Study-owned domain ports and focused application services
                 |
 dataset, preprocessing, split/training, results and visualization state
```

GUI、Assistant 和 Python 共用 `ApplicationService` 的命令、確認與查詢。每個 `Study`
持有分析資料與寫入權。服務從準備到提交保留寫入權，衝突立即拒絕。耗時準備可放開資料鎖，
讓已提交的結果保持可讀。不同研究各自運作。

同一研究中開啟的服務共用已提交的版本、匯入決策、電極位置和切分設定。各服務分別管理
自己的畫面簽收與關閉狀態。寫入者重入 `get_state()` 可讀到正在處理的資料。
只有同一服務的寫入執行緒能看到暫存中的版本。其他執行緒與其他服務透過
`get_view_publication()` 或狀態查詢讀取上一次提交的版本。重設資料後，舊版確認會失效。

每個研究共用一組訓練與 Saliency 訂閱。訓練完成時先發布結果，所有要求簽收的畫面
都收到該版本後，再送出一次完成通知。若等待中的畫面關閉，原有交付機制會重新檢查
其餘畫面。最後一個服務離開時解除訂閱。

訓練啟動與關閉互斥，背景執行期間仍可請求停止。關閉先阻擋新修改、停止訓練，
再取得同一份寫入權完成清理。若命令回呼要求關閉自己的服務，先阻擋新修改，
待命令完成後可重試關閉。替代服務啟用時，舊服務已完成共用工作清理。

| 同步範圍 | 保護的操作 | 等待限制 |
| --- | --- | --- |
| Study 寫入權與資料鎖 | 寫入權涵蓋同一修改的準備、提交與通知。資料鎖只保護讀寫一致性 | 第二個寫入者立即被拒，已提交的查詢不排隊 |
| 服務快取 | 同一 Study 只建立一個共用服務，關閉成功後依實例身分移除 | 關閉期間不持有快取鎖等候資料鎖或背景工作。失敗時保持原服務 |
| 訓練與 Saliency | 管理器以同一把鎖維護訓練身分和 Saliency 世代。訓練啟動與關閉另行互斥 | 工作結束與回呼交付在管理器鎖外等候 |
| 發布與畫面簽收 | 寫入端一次替換整個版本，讀取端保留該版本後自行複製。發送者交付期間記住較新的待送版本 | 複製歷史不阻塞新版本。呼叫觀察者時放開發送狀態鎖，直到畫面簽收才算送達 |

## Current responsibilities

`ChangedState.between` compares the published snapshots before and after a command.
Synchronous training merges these flags across its phases so an intermediate change
remains visible in the result. The flags describe changes and grant no permission
to mutate a Study. The service still checks the current revision before committing.

During import, the resource scope carries the ordered path matches from admission.
Only resolved recordings can be read. Missing selections remain available for review.
Both the live label import and recipe replay use `event_values.external_label_decisions`.
The live import supplies counts only when its selected targets agree. Replay preserves
explicitly reviewed decisions. Event codes keep their original identity when sorted.

| Area | Current owner and boundary |
| --- | --- |
| Command admission and result envelope | `backend/application/service.py:ApplicationService` serializes product commands, maps failures to `CommandResult`, owns confirmation/admission boundaries and exposes read APIs. Its command handlers compose focused services instead of duplicating their mutations. |
| State, capabilities and publication | `StateSnapshotService` builds serializable state from domain ports; `ApplicationViewCoordinator` commits coherent revisions; `ApplicationPublicationLifecycle` and `ApplicationViewEventPublisher` publish them. `get_state()` takes the command lock and strictly rebuilds state; `get_capabilities()` reads the effective policy from a publication; `get_view_publication()` returns committed truth and may only recover an unusable publication when a safe try-lock permits it. |
| Query-only access | `ApplicationService` checks generation and lifecycle. `QueryStateCommandService` projects `state` and `data_summary` from that committed revision. Only `state` attempts non-blocking recovery of a pending Saliency result. Queries of mutable objects use the command try-lock and return a recoverable failure when busy. |
| Import and data interpretation | `DataInterpretationCommandService` coordinates scan, review, preview, validation, recipe and apply. `InterpretationReviewIdentity` checks the published revision's generation, scan and candidate against the actual review. `DataInterpretationSessionState` holds the staged session. `DataInterpretationApplyService` applies reviewed metadata and labels. |
| Preprocess, epoch and montage | `PreprocessCommandService` owns preprocessing commands and pipeline invalidation. `BidsMontagePreparationCoordinator` prepares BIDS montage promotion and only commits through the application publication boundary. |
| Split and training | `TrainingCommandService` owns saved-split start/discard orchestration: it asks dataset generation for an unpublished audited candidate, admits its resources, commits it and starts training. Failed starts restore the earlier dataset/trainer publication. `ApplicationService` retains command admission and synchronous terminal publication, not a second training-start path. |
| Evaluation, visualization and saliency | `AnalysisCommandService` owns those analysis commands. Detached render publishers/work controllers publish only against an admitted, current training/publication boundary. |
| Reset, close and cancellation | `ApplicationService` resets the session and coordinates synchronous training completion. `ApplicationShutdownLifecycleCoordinator` handles shutdown. `OwnedWorkRegistry` tracks cancellable operations. |

Epoch dialog setup and command execution share the validated setup builder in `PreprocessCommandService`.
Interpretation, dataset generation and training command services are cached lazily on first use;
handler bindings and state/reset callbacks do not materialize those owners during cold queries.
There is no method-by-method lazy proxy layer.

Preprocessing preparation receives the captured source sequence explicitly through the existing
Study-owned service; it does not create a temporary Study or another observable service. Processors
own detached copies, and commit rechecks the source identity before replacing the pipeline.
`DatasetSplitSpecification` owns pure domain-config conversion and workflow validation shared by
preview and generation; UI readiness checks do not import the mutable dataset-generation owner.

`TrainingOperationMonitor` owns the physical monitor threads for admitted training and saliency work,
including exact producer-generation matching and physical-exit joins. `OwnedWorkRegistry` remains the
operation-state authority; `ApplicationService` retains admission, result decoration and background-wait
ordering. A terminal operation snapshot does not by itself prove that its monitor thread has exited.

For detached model summaries, `AnalysisCommandService` captures the exact plan/run and model inputs,
then revalidates those identities and refreshes the result catalog. `ApplicationService` retains the
two lock/admission boundaries, trainer/publication freshness, cancellation and final result envelope;
model construction/inspection runs outside the command lock. Unrelated completed folds may refresh the
catalog, but a substituted summary target cannot publish the old model text.

The existing montage coordinator normalizes and validates a manual override before selection;
`ApplicationService` retains lock/admission, trainer freeze/no-op, live Epoch projection and publication.
`DatasetStateService` owns the preprocessed-first/loaded-fallback detached summary row selection used by
initial and subsequent view publications; consumers do not rebuild that selection policy.

The table names ownership, not a promise that every class is small. `ApplicationService` remains an
integration point with substantial composition responsibility; new behavior should first reuse the
focused owner above, and must not turn it into a second policy or state layer.

### Python replay, import estimation and analysis

The desktop script editor asks `ApplicationService.get_python_script_preview()` for a committed
view. The service checks ongoing work and holds the read boundary while projecting the Study.
`XBrainLab/scripting/render.py` formats the reviewed steps as Python literals and calls.
`scripting/execution.py` builds an independent Session from the edited source. The application
service checks the publication generation before applying its results to the desktop.

The import preflight estimates signal data, label carriers and sidecars in
`load_data/import_resource_estimation.py`. The resource guard compares the estimate against
available memory and the confirmation policy. Header inspection and later admission of the
actual source bytes protect different points in the import.

`splitting/allocation.py` resolves the subject scope, seed and eligible groups.
`splitting/cross_validation.py` ranks candidate folds and repairs their memberships
within the existing attempt limit. Application dataset generation audits the candidate and
publishes the materialized datasets. To locate a subject's actual fold membership, read
`epoch_data.subject` through that dataset's `train_mask`, `val_mask` and `test_mask`,
and resolve the indices in `epoch_data.subject_map`. For completed runs, the visualization
query derives evaluation and saliency choices from the same admitted folds.
`evaluation/folds.py` verifies held-out masks against saved predictions, and
`evaluation/metrics.py` computes class metrics for individual and pooled results.
`saliency/attribution.py` computes the requested methods. The run record stores their
arrays and verifies the context and manifest through `saliency/provenance.py` and
`saliency/artifact_integrity.py` before reopening them.

## State, publication and lifecycle contracts

- A product mutation is admitted under the application command boundary. Downstream-replacing work
  captures pipeline identity and either commits a coherent replacement or restores/marks the result as
  failed; it does not expose a half-applied dataset/training transition as success.
- The view publication combines a state snapshot, training read boundary and revision/generation.
  Published state and data-summary queries consume committed truth without waiting on a mutation. Other
  object-bearing queries must acquire the command try-lock or fail recoverably; `get_state()` is the
  strict refresh API, not an interchangeable non-blocking reader.
- Detached preparation and rendering check freshness at their commit boundary. Cancellation is owned and
  cooperative: the registry can request cancellation and close waits only for defined quiescence points;
  third-party numerical work cannot be promised instantaneous interruption.
- Close is idempotent and fences further command admission before releasing observers and runtime-owned
  work. A closed service returns a stable rejection rather than silently reconstructing application state.
- Training start does not publish a merely previewed split. Candidate preparation, resource confirmation,
  materialization and rollback diagnostics preserve the distinction between a rejected candidate and a
  committed run.

## Data and result semantics

Import is a reviewed workflow, not arbitrary file mutation:

1. Source discovery and resource admission establish the selected files and bounded reader scope.
2. Preview/validation produce a reviewed interpretation candidate, including explicit label and metadata
   decisions. Content/path identity checks prevent an accepted review from being applied to changed input.
3. Apply updates admitted loaded EEG carriers and uses atomic/rollback-aware label operations. A failed
   rollback is reported as unknown state instead of being presented as a safe retry.
4. Preprocess/epoch replacement invalidates downstream training through the pipeline transaction.

Formal BIDS selection and reviewed non-BIDS mapping use the same product boundary, but this is not a full
BIDS validator and does not imply support for every proprietary format. Event, label, epoch and scientific
interpretation limits remain product limits in [current.md](../current.md), not backend guarantees.

Split planning records the allocation/audit used by Train. The train path materializes that saved
candidate before resource preflight, then commits it only when admission succeeds; it does not treat a UI
preview as a result. Each completed run persists separate inference records for non-empty training,
validation and test loaders after checkpoint selection. An evaluation/render request binds one exact
plan/run-or-aggregate/split identity: a run never borrows another run's predictions, and an aggregate pools
only the requested split across its eligible completed runs.

`TrainRecord.complete_evaluation()` owns final record publication, export and in-memory rollback.
The holder supplies computed split evaluations, not direct restoration of record storage fields.
Its existing state tracker keeps completion unstable until export succeeds; this is not a multi-file
disk transaction or crash-durability guarantee.

`TrainRecord` owns result selection rather than exposing its raw storage map. The legacy primary `eval`
record remains the held-out compatibility/saliency record; split-qualified sidecars remain distinct.
`get_saved_evaluation_record()` returns only an exact stored split, while
`get_evaluation_record_for_split()` may use a matching primary record. Training history requires the exact
saved test record; Evaluation may use a matching primary fallback. Analysis, state and render code use
these named queries, preserving both artifact format and publication ownership. Evaluation, visualization
and saliency publish detached artifacts only when their source identity is current; their numerical or
scientific validity is outside this architecture contract.

Saliency renderers consume only detached `SaliencyRenderData`, not live `EvalRecord` or `Epochs`
objects. `SaliencyRenderPublisher` owns artifact/context validation and source identity checks;
the render work controller prepares the requested variants and retains cancellation/commit fences.
The publisher resolves Subject choices from the admitted evaluation split and verifies saved label
order and per-class trial counts before slicing class-grouped attribution rows. Subject filtering
precedes normalization and cross-fold pooling; it neither recomputes attribution nor changes the
All-subject per-trial weighting. The selected subject travels with detached data and render identity,
so an earlier subject request cannot publish into a newer selection. Missing classes retain their
identity with empty arrays, which the selected-subject view omits or presents as no data.
Renderer class resolution and numerical plotting remain presentation responsibilities, not a second
artifact admission path. Model/data provenance, semantic artifact integrity and filesystem transport
integrity protect different boundaries and are intentionally retained.

Saliency cancellation remains owned by the training manager. The holder passes its existing
cancellation predicate into the evaluator, which checks before work, between batches and attribution
methods, and before result assembly. In-flight Torch/Captum calls are not preempted. The holder still
releases the model in `finally`, and current-job checks plus batch publication prevent partial or
cancelled updates from replacing previously published results.

Saliency resource admission follows those same retained training holders: evaluation split
selection is shared with recomputation, and batch size, model and device come from the
completed runs rather than later training settings. It accounts for completed records and
checks every device used by the selected holders. These are conservative memory estimates,
not a promise that every model or native allocation fits the available memory.

## Persistence and artifact filesystem boundary

Training/evaluation persistence passes through `training/record/artifact_store.py`, not arbitrary object
pickles. Its versioned JSON manifest, non-pickle NPZ and tensor-only checkpoint formats are part of the
current artifact contract. The training record/result-query rules above select a record; they do not waive
artifact identity or integrity checks.

- One bounded IO operation retains and rechecks the full output-directory identity. A changed or substituted
  parent fails the operation rather than redirecting publication.
- POSIX artifact leaves are opened directory-descriptor-relative with `O_NOFOLLOW`; Windows uses native
  reparse-point-safe handles. Both reject non-regular and multi-hardlink leaves.
- Temporary leaves are exclusively created and a verified retained parent performs the atomic replacement.
  Readers use the same trusted-parent/regular-leaf checks, so a leaf substitution cannot be accepted between
  validation and publication.
- JSON/NPZ publication is atomic per file, not per pair. Before overwriting an existing numeric payload,
  the writer retains a bounded-memory backup under the same directory identity. An ordinary manifest
  replacement failure restores that payload; a failed restoration retains the recovery file and reports
  both failures. Identity failure prevents further recovery through an untrusted path. This does not
  promise crash durability or concurrent-reader/writer snapshots; readers reject mismatched hashes.
  A cleanup failure after successful publication may still report an error with the new pair committed.
- Source/training/result identity is validated before a result is considered current. This protection is
  distinct from the admission boundary for a user-selected pretrained weight or EEG source reader.
- Generated validation evidence belongs under ignored `build/` locations described in
  [validation README](../validation/README.md), not as product authority.

This is a bounded artifact filesystem contract, not a claim that Windows NTFS junction/reparse behavior has
received every real-machine acceptance scenario.

## Public diagnostic and log privacy boundary

`backend/utils/public_diagnostics.py` is the shared boundary for public logs, exception/result messages,
Assistant feedback and UI interaction outcomes. Public projection redacts full POSIX, Windows and UNC paths
to a display basename plus an opaque path reference, masks subject/participant/patient and BIDS `sub-*`
identifiers with process-local non-reversible references, removes controls/escape sequences, and bounds
recursive structured values. Product modules must not install a bypass file/stream handler or show raw
backend exceptions directly in a UI sink.

`CommandResult.to_internal_dict()` is the detached in-process projection. `to_dict()` is the compatibility
public-safe projection and delegates to `to_public_dict()`; exports, support output and Assistant payloads
must retain that public projection rather than expose internal diagnostics. Detailed disclosure is an
explicit controlled diagnostic mode, never a settings/UI toggle; it remains local-only, needs user review
before sharing, and must be removed after diagnosis. It is not an automatic-upload channel.

The default logger redacts before console/file delivery and uses bounded rotation: active `5 MiB` plus five
backups (about `30 MiB` nominal maximum). POSIX log directories/files are revalidated owner-only (`0700` /
`0600`). On Windows, the opened directory and each active/marker/backup log receive and read back a
current-user-only protected DACL; failure of owner/DACL/ACE/reparse verification disables the file sink and
keeps only redacted console logging. This does not claim protection from Administrator/SYSTEM, same-account
malware, ancestor-junction races, non-NTFS behavior or a substitute for Windows native acceptance. Detailed
logs must not be placed on shared or network locations.

## Artifact and diagnostic limits

The boundaries above prevent specified accidental disclosure/substitution paths; they do not establish
zero data leakage, a deployment security certification, or a complete platform security review.

## Current limits and change rules

- This is a desktop source baseline, not a signed installer, full clinical workflow, complete BIDS
  implementation, arbitrary-data/model guarantee or scientific certification. See
  [current.md](../current.md) for the supported product surface and limitations.
- Automated unit/source/integration evidence proves bounded contracts. It does not replace real-data
  diversity evidence, Windows native interaction, or user manual acceptance. A fresh product-source
  candidate follows the applicable exact-source process in [validation README](../validation/README.md);
  its currently pending work is recorded only in [planning/now.md](../planning/now.md).
- Existing domain controllers/adapters may remain behind `Study` ports or in low-level tests where they
  express domain operations. They are not a permitted alternate product command surface, and no retired
  facade/controller compatibility layer should be reintroduced merely for old callers.
- New backend abstractions must clarify responsibility, remove duplicated policy or isolate a necessary
  unsafe/external seam; caller count alone does not justify or prohibit extraction. They must preserve
  the command spine, state publication, cancellation and privacy contracts above.

## Related architecture references

- [Architecture overview](README.md) provides the cross-layer map.
- [Data layer](data_pipeline.md) describes source/import/storage boundaries.
- [Assistant architecture](agent.md) describes the Assistant contract and its command-spine use.
- [Frontend architecture](ui.md) describes how views consume publication rather than own backend
  state.
