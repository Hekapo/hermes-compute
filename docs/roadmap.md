# Hermes Compute: what is worth keeping?

**Decision proposal · 26 December 2026. Freeze expansion.** Keep the Linux controller, named Linux/Windows
Worker recipes and chat return for explicitly requested work. Test a recurring build that needs no model
first. Use native Hermes delegation for a second opinion by default. Test the project agent separately only if
a real task needs restricted access to current files or a different inference host.

Success means **one ordinary chat and two useful results**. While the other computer works, the main agent
completes a different part, checks the returned evidence and gives one answer in the originating chat. A
device marked ready, two busy processes or a completed queue card are not that outcome. There is no end-to-end
return-on-investment measurement, gaming acceptance or proof of scale. This plan authorizes no runs,
configuration changes or rollout.

The hypothesis worth testing is that checking the exact allowed files, recovering an interrupted attempt and
returning verified bytes to the right chat saves more work than those safeguards cost to maintain. Parallel
execution alone is not a reason to own the stack.

## What the evidence supports

Source review: `4325c04` plus the working-tree monitor and queue-read fixes. The links below point to
implementation and test cases, not fresh test results or proof of the installed version. Keep the
[architecture](architecture.md), [standalone Worker](core.md), [queue](queue.md) and
[collaboration](collaboration.md) guides as operating references.

- **Build or pinned review (`task_id`).** The [dispatcher](../src/hermes_compute/controller/dispatch.py)
  checks the originating chat, recipe and snapshot. For a build it checks the attempt, exit, size, SHA-256 and
  cleanup, then rechecks the file on retrieval. A pinned plan reports readiness, not a time saving. The tools
  can wait or return early; the first call can enqueue. Do not use them to refresh a screen.
  [Delivery and corruption tests](../tests/unit/test_dispatch.py) use fixtures. A
  [reference APK](../src/hermes_compute/platform/android.py) without an approved output hash is not
  independent verification. An unsigned APK is not an update. Count the cost of making a reference build if
  one is needed.
- **Background review (`job`).** The [plugin](../plugins/hermes-compute/__init__.py) requests completion
  delivery where supported. The [job runner](../src/hermes_compute/controller/compute_jobs.py) distinguishes
  waiting for a slot from an uncertain handoff. [Chat tests](../tests/integration/test_jobs_chat.py) mock the
  launcher. A `job` is not a recipe card, and a notification request does not prove that the main agent
  resumed. A direct text opinion has no project tools.
- **Scope, not just Git.** [Source selection](../src/hermes_compute/repository/source_tree.py) uses Git
  candidates and approved extras but reads current working bytes. `focus` is not a boundary. The
  [Windows project agent](../src/hermes_compute/agents/project_agent.py) gets project tools, not a general
  shell. [Tests](../tests/unit/test_source_tree.py) exercise read-only references and rejection of changed
  inputs. Applying a proposal requires a separate owner decision; a matching digest checks the proposal, not
  human consent. Trusted machines and code are still required.
- **Recovery is limited.** After a recorded active build, `_recover` requests the same attempt on the saved
  route, not another run. [Linux link-loss coverage](../tests/integration/test_link_loss.py) cuts local stdio.
  [Scheduler tests](../tests/e2e/kanban_live.py) use a real board with simulated transports.
  [Host exclusion](parallel.md) depends on recognizable aliases and one scheduler root. None of this proves
  exactly-once execution after power loss, recovery of a dead project agent or cross-controller exclusion.

### Reported field observations, not benchmarks

- An offline PC used 3.09 s of a 7 s sequential probe budget. The laptop needed about 5 s; only 3.91 s
  remained. One complete monitor call after parallel probing took 5.56 s and showed the laptop ready.
  [Probe concurrency](../src/hermes_compute/controller/compute.py) applies to `monitor=True` (including
  analysis selection), not all builds or project jobs. An exhausted window means `unchecked`, not `offline`.
- A real pinned laptop review completed **after** an owner-approved retry with the old attempt archived. The
  pinned input moved to a separate approved directory. This was not unattended recovery. The
  [managed relay](../src/hermes_compute/agents/managed_session.py) can use controller inference. A remote
  agent does not establish GPU relief, fewer tokens or an independent model. Adding a profile also invalidated
  a [device binding](../src/hermes_compute/controller/model_task.py) on the same PC. Registration was restored
  without broader rights. Count that intervention.
- Pocket 79 showed both devices after manual refresh. The second fix, for transient `QueueBusy`, was installed
  later. The [test cases](../tests/unit/test_monitor.py) specify: retry the local history read, retain
  telemetry without plans if history is unavailable, and do not invent an empty queue. That earlier phone
  observation does **not** validate the second fix.

**Pocket scope.** The earlier Pocket `COMPUTE_PLAN.md`, `COMPUTE_RESEARCH.md` and `COMPUTE_ACCEPTANCE.md` are
historical proposals and component evidence. `COMPUTE_A1_RESULT.md` supports a non-management overview source,
not A0 chat completion. Follow `COMPUTE_CLIENT_CONTRACT.md` v1: read devices on entry, retry failed probes via
the existing Refresh action, and refresh recent recipes independently. Do not revive periodic device polling.
`ready` on a task means queued; `no_online_device` is temporary. Neither the overview nor a `MEDIA:` pointer
proves phone delivery. Keep A0 and file saving (F1) separate; defer a job list (J1), new notifications (N1)
and controls.

## What could replace it

The two market reviews covered 12 options by documentation, not head-to-head runs. These are candidates, not
verified installations. Compare the smallest alternative that satisfies the same safety rules. If the task
does not require Windows, include an ordinary local background build before considering a network service.

| Need | First alternative and trade-off |
| --- | --- |
| Independent review in Hermes | [Native delegation](https://hermesagent.com/docs/user-guide/features/delegation) can return in the background on supported routes. Its optional local worktree starts at HEAD and can fall back to a shared workspace. [SSH machines](https://hermesagent.com/docs/user-guide/features/execution-on-this-computer) route tools; that alone does not move inference. Try a read-only subagent before maintaining another agent runtime. |
| One known Windows builder | [OpenSSH](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_install_firstuse?tabs=powershell) plus a fixed, [on-demand Windows task](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/schtasks-run), no timer. [IgnoreNew](https://learn.microsoft.com/en-us/windows/win32/taskschd/taskschedulerschema-multipleinstancespolicytype-simpletype) suppresses overlap only while running. Include the cost of a restricted account, input checks, stable request IDs, retrieval, cleanup and chat return. Compare direct use of the existing Worker too, to isolate the queue's value. |
| Several trusted Git peers | [Agent Bridge](https://raw.githubusercontent.com/cruxbitlabs/agent-bridge/main/docs/jobs.md) already selects peers, runs background jobs in worktrees and retrieves files. A [full SSH pairing](https://raw.githubusercontent.com/cruxbitlabs/agent-bridge/main/docs/security.md) grants more than a named recipe. Its security guide describes sandboxed jobs on Linux, but only messaging on Windows in the safe tier until a bridge user exists. Syncing a Git ref does not enforce a file allowlist. The optional [task pool](https://raw.githubusercontent.com/cruxbitlabs/agent-bridge/main/docs/messages-and-tasks.md) can reopen expired claims. Do not infer the old process stopped. |
| A persistent worker pool | [Longarm](https://github.com/lubobill1990/longarm) is the closest scheduler replacement: detached jobs, CPU and memory placement, [job limits, uncommitted file transfer and same-ID/spec lookup](https://raw.githubusercontent.com/lubobill1990/longarm/main/docs/usage.md). Automatic placement needs a hub; targeting a known worker can work without one. [Workers use a shared account by default and offer per-user isolation on Windows and Linux](https://raw.githubusercontent.com/lubobill1990/longarm/main/docs/security.md). Test the exact file boundary and owner/chat return rather than presuming equivalence. |

**Discard for this use case:**

- A second workspace. [Orca](https://orca.dev/docs/cli/orchestration) and [LeapMux](https://github.com/leapmux/leapmux) offer agent coordination. [Wemux Community](https://github.com/wemux-ai/wemux)
  is a close substitute for the whole main-chat, worker and diff-review flow, but would introduce a separate
  control plane instead of keeping the existing chat.
- CI or runbook infrastructure for occasional requests. [Jenkins](https://www.jenkins.io/doc/book/pipeline/syntax) can queue concurrent requests
  rather than deduplicate them; [Woodpecker CI](https://raw.githubusercontent.com/woodpecker-ci/woodpecker/v3.21.0/server/queue/fifo.go) v3.21.0 FIFO requeues expired tasks. A
  [Rundeck](https://docs.rundeck.com/docs/manual/jobs/creating-jobs.html) retry is a new execution, not recovery of the previous result.
- Premature optimization. [FASTBuild](https://fastbuild.org/docs/features/distribution.html) distributes compilation and [Gradle Build Cache](https://docs.gradle.org/current/userguide/build_cache.html)
  reuses outputs. Neither answers who may receive a result. Revisit only for a measured build bottleneck.

**Cost of keeping our own.** At `4325c04` the package alone had 53 Python files and `tests/` had 56 Python
files, not 56 test cases. The ongoing cost is compatibility:
[internal Kanban APIs and archive schema](../src/hermes_compute/controller/compute_kanban.py), process
notifications, SSH and Windows isolation, pinned tools, grant renewal, retained results and two client
contracts. The background queue [caps records at 1,024](../src/hermes_compute/controller/compute_jobs.py); a
clean Worker does not clear controller history. A replacement also costs migration and any missing safeguards.

Do not build another chat, general shell, scheduler, discovery system, automatic CI, extra controls or logs.
Defer reverse initiation, more hosts and new caches. Keep the
[manual workflow](../.github/workflows/check.yml) manual. Account for existing
[idle sync](../src/hermes_compute/projects/project_dispatch.py) on active fixed lists; that is file transfer,
not a build trigger.

## Proposed decision tests, in order

**Demand first:** fewer than three genuine requests of a given kind in 30 days means maintenance only for that
path. Do not manufacture work to qualify.

Use only separately approved isolated fixtures, accounts, chats and roots. Use existing receipts, a stopwatch
and before/after inspection; no permanent instrumentation. Stop at the first failed safety check. A missing
measurement is not a pass.

### 1. One request, one result

Ask for one pinned Windows build without a model while the main agent checks a different contract. Name no
tool or device ID. An ambiguous request must lead to clarification and zero starts. Prove overlap with a
substantive local result produced between remote start and finish, not while merely queued. Verify the saved
bytes, expected contents, attempt, snapshot, exit, size, SHA-256 and cleanup.

Reconnect to the same saved chat: one checked answer, no user nudge or panel visit. Deny access to the result
from a second chat or after grant revocation. Repeat retrieval without a second execution. For Pocket, check
actual display and saved bytes separately.

### 2. Intermittent machines

- **Overview only:** with one host asleep, repeat ten refreshes including transient and sustained board
  contention. Require the responsive host in all ten within the 15 s client deadline, no fabricated history
  and zero submissions from viewing.
- **Scheduling:** with all eligible hosts offline, submit the same recipe twice: one waiting card, zero
  starts, then one start after reconnect. Require at most one simultaneous assignment across two aliases of
  one host. With no submitted work, require zero starts from a commit, timer or refresh.
- **Failure:** cut the link after start, during return and after acknowledgement; separately restart the test
  controller and Worker. Require at most one start per request, same-attempt retrieval or explicit unresolved
  status, no silent change of host, route or model. A blocked retry needs reconciliation, owner approval and
  preserved history. Corrupt a byte or change the snapshot: no accepted artifact.

### 3. Gaming and disk space

[Configured activity checks](../src/hermes_compute/platform/meters.py) gate admission; the
[build stop callback](../src/hermes_compute/worker/worker_main.py) checks cancellation and space, not
continuous game protection. Require zero starts when paused, gaming or missing required readings.

Compare three matched five-minute game scenes alone and with a job already running at game start. Stop on
visible stutter or over 5% regression in p95 or p99 frame time; exclude that PC from concurrent work. Check
cancellation leaves zero child processes before reuse.

After success, cancellation and reconciled failure, require zero leftover temporary workspaces or branches and
zero job writes outside approved roots. Measure peak and retained bytes on both ends against preset quotas and
reserves. For the Worker object cache, check expiry at the
[next cache write](../tests/integration/test_storage.py), not by the clock alone. Keep unresolved evidence
bounded and intact.

### 4. Independent review, only if needed

Use `compute_start` with an approved project, not the fixed `compute_review` recipe. Give the reviewer a
contract and implementation, not the main agent's conclusion. Have the main agent derive cases independently.
Use a hidden defect and a clean control. Require a reproducible finding, no invented defect, the exact
approved uncommitted bytes, no transmission of an excluded test marker, no reference write, no automatic apply
or push. Reject a stale grant before sending content and a changed snapshot before apply. Verify a single
`compute_result` retrieval on notification. Without notification, check the original `job` on the next turn
and count any extra prompt. Verify the execution host and inference endpoint separately. Compare against
native delegation with the same model and budget; report controller-backed review separately, never as
inference offload.

## Continue or freeze each use case independently

- **Compare five matched pairs** against the simplest safe alternative, alternating order with two cold and
  three warm pairs. Use identical inputs and acceptance criteria within a pair, fresh isolated request
  identities between pairs and no cached completed answers. Time from request to checked chat result,
  including setup per task, waiting, transfer, verification, recovery and cleanup. Keep the same main-agent
  task, toolchain and machine availability. Set a deadline per pair before starting. Verify actual starts on
  the Worker; controller timestamps alone can include waiting. Count manual steps, wrong answers, retries and
  failures; never drop a failed pair or count an incomplete comparison as a win. Worker time alone is not the
  metric.
- **Go** only with all applicable safety checks, five complete pairs, five accepted Compute results with real
  overlap, no lower quality, no increase in operator actions, at least four faster pairs and at least 20%
  median paired time reduction (`1 - Compute time / baseline time`). Also require positive 30-day net time:
  actual blocking minutes saved at observed usage minus extra setup, upgrades and support minutes not already
  timed. Report model use separately. These thresholds are proposals, not measured returns or statistical
  proof.
- **Otherwise freeze** that path. If native review suffices, keep it native. If only the Worker earns its
  cost, retain named recipes and checked return, not a growing agent platform. If a simpler solution passes
  the same gates at lower total cost, prefer it. If no safe comparison is possible, report the unmet
  requirement rather than claiming savings. Freezing means no new features, not deleting evidence or changing
  a running installation.
