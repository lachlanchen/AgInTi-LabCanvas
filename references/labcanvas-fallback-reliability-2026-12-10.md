# Bounded fallback and safe recovery

LabCanvas keeps Codex as the configured primary backend and AgInTi as the
fallback adapter. AgInTi retains its configured DeepSeek/LocalLLM provider order.
Changing providers does not change the task, chat, permissions or delivery gate.

## Failure classes and repairs

| Failure | Runtime behavior |
| --- | --- |
| A wrapper exits while a native child holds stdout/stderr open | Cleanup addresses the original owned process group even after its leader exits, escalates termination for surviving group members and bounds pipe draining. |
| Each provider or context recovery receives a fresh full timeout | Providers, missing-session recovery and context recovery share one monotonic AgInTi turn budget. A second provider receives only the remainder. Exhaustion is recorded without rewriting the preceding actual exit. |
| Timeout discards partial backend output | The private result retains structured progress flags when present, bounded stderr, and the exact captured stdout byte count/hash. A partial success envelope never turns a timed-out process into success. |
| A quota keyword masks a permission or sandbox refusal | Permission/approval/policy refusals take precedence, including when accompanied by timeout or quota text. Provider switching cannot bypass the refusal. |
| An error after tools is mistaken for a pre-inference failure | Reported execution/tool activity prevents full-request replay. An existing saved worker session also requires an exact-goal checkpoint continuation rather than assuming error text proves zero execution. |
| A matching goal still contains an unfinished tool call | Checkpoint recovery requires durable results for outstanding tool calls. Pending or malformed call records stop automatic continuation. |
| Context-size rotation discards a worker's tool history | Proactive rotation is limited to tool-free response roles. A worker with reported execution cannot be reset into a fresh task merely because its context is large. |

Worker checkpoints still require the exact workspace pointer, session identity,
current goal and active goal contract. A permission refusal, uncertain effect or
unverified checkpoint remains an explicit recovery boundary, not an invitation
to run the original request on another model.

The opt-in cross-backend read-only replay setting now additionally requires a
read-only sandbox and explicit `tool_activity_read_only: true` evidence. The
setting alone is not evidence that previously invoked tools were harmless.
Absent execution flags are recorded as unknown in attempt summaries, not as
proof that no tool ran.

## Evidence and recovery

`provider_attempts` includes each provider's allocated remaining timeout,
elapsed time, structured reason, retry mode and available execution flags.
Session recovery retains the preceding failure summary. Diagnostics remain
private; they are not recipient-facing chat messages.

The AgInTi budget is shared across its own providers and context recovery. It
does not replace the caller's outer watchdog or change the primary Codex
attempt's separate policy budget. Process termination and bounded pipe draining
are cleanup, not a new inference allowance.

Before deliberate recovery:

1. Identify the exact task, source and failure stage. Check backend execution
   separately from transport login, source availability and delivery.
2. Reuse completed task artifacts or a verified current checkpoint. Do not
   replay a publication, generation, send or uncertain tool call.
3. Resolve a genuine permission/login/provider/runtime blocker at its own
   layer. Keep account, paid-credit, sandbox and exact-chat boundaries intact.
4. Reprocess only the selected safe task through the existing CLI. Do not reset
   intake cursors or drain the historical failure backlog.
5. Require the ordinary artifact, coverage and native delivery receipts before
   reporting completion.

## Offline validation

```bash
PYTHONPATH=src python3 -B -m unittest \
  tests.test_labcanvas_fallback_reliability \
  tests.test_wechat_agent_backend \
  tests.test_wechat_codex_sessions \
  tests.test_aginti_fallback_acceptance \
  tests.test_wechat_completion_audit \
  tests.test_wechat_task_worker
```

The focused run passed 804 tests. New regressions include controlled real local
process groups whose wrapper exits or whose child ignores termination, a large
quoted/unicode prompt carried on stdin through a fake CLI provider handoff,
shared-budget exhaustion, exact timeout-byte hashing, pending tool-call refusal
and worker-history preservation. Provider and transport integrations are mocked
or replaced by isolated local fixtures; these checks do not establish live
DeepSeek/LocalLLM availability, model quality, source retrieval or chat delivery.

Earlier safeguards remain covered: service-PATH/Node pairing, model-access
classification, worker timeout selection, exact-current-request handoff,
internal-output rejection, retained-source coverage and exhausted-task guards.
No model defaults, account configuration, transport profiles or runtime services
are changed by this patch.
