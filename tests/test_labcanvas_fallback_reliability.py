"""Offline incident regressions: no provider, chat, device or service calls."""
from __future__ import annotations

import json
import hashlib
import ctypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests.test_wechat_agent_backend import load_backend
from tests.test_wechat_codex_sessions import load_sessions


class FallbackReliabilityTests(unittest.TestCase):
    def test_policy_fallback_for_one_turn_does_not_pin_the_next_turn(self):
        backend = load_backend()
        calls = []
        def run(prompt, *, attempt, **kwargs):
            calls.append((attempt["backend"], prompt))
            if len(calls) == 1:
                return {"ok": False, "returncode": 1, "reason": "insufficient_quota"}
            return {"ok": True, "message": "answered"}

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=True), (
            mock.patch.object(backend, "run_single_backend_attempt", side_effect=run)
        ), mock.patch.object(backend, "enqueue_codex_shadow_review"):
            args = dict(backend="codex", chat_name="isolated", role="fast", model="test",
                        reasoning_effort="low", sandbox="read-only", timeout_seconds=5,
                        workdir=Path(tmp), backend_config={"fallbacks": {"purchased_credit_retry": False}})
            for prompt in ("first", "second"):
                self.assertTrue(backend.run_agent_session(prompt, **args)["ok"])
            self.assertFalse(backend.fallback_to_aginti_enabled({"fallbacks": {"aginti_enabled": False}}))
            self.assertFalse(backend.fallback_to_aginti_enabled({}, primary_backend="claude"))
        self.assertEqual(calls, [("codex", "first"), ("aginti", "first"), ("codex", "second")])

    def test_step_limit_never_replays_worker_request_on_another_provider(self):
        backend = load_backend()
        stopped = {"ok": False, "reason": "max_steps_reached", "returncode": 1,
                   "tool_activity": True, "thread_id": "test-session"}
        self.assertEqual(backend.classify_backend_failure(stopped), "max_steps_reached")
        for verified in (True, False):
            with self.subTest(verified=verified), mock.patch.object(
                backend, "aginti_durable_session_exists", return_value=verified
            ) as checkpoint, mock.patch.object(backend, "run_aginti_provider_once", side_effect=[
                stopped.copy(), {"ok": True, "message": "done"}
            ]) as run:
                result = self.chain(backend)
                self.assertIn("exact current request", checkpoint.call_args.kwargs["expected_goal"])
                self.assertEqual(bool(result.get("ok")), verified)
                self.assertEqual(run.call_count, 2 if verified else 1)
                if verified:
                    self.assertTrue(run.call_args.kwargs["resume_checkpoint"])
                    self.assertEqual(run.call_args.kwargs["session_id"], "test-session")
                else:
                    self.assertTrue(result["checkpoint_unverified"])

    def chain(self, backend, **overrides):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        args = dict(
            prompt="exact current request", chat_name="isolated-test", role="worker",
            model="aginti", reasoning_effort="low", sandbox="workspace-write",
            timeout_seconds=30, workdir=workspace,
            backend_config={"provider_chain": ["deepseek", "localllm"]},
            previous_id="", new_session_id="test-session",
        )
        args.update(overrides)
        return backend.run_aginti_provider_chain(**args)

    def test_provider_handoff_only_gets_remaining_budget(self):
        backend = load_backend()
        clock = [100.0]
        budgets = []

        def run(*args, **kwargs):
            budgets.append(kwargs["timeout_seconds"])
            clock[0] += 21
            return {"ok": False, "returncode": 1, "reason": "provider unavailable"}

        with (mock.patch.object(backend.time, "monotonic", side_effect=lambda: clock[0]),
              mock.patch.object(backend, "run_aginti_provider_once", side_effect=run)):
            result = self.chain(backend)
        self.assertEqual(budgets, [30, 9])
        self.assertEqual(result["provider_attempts"][0]["elapsed_seconds"], 21)

    def test_exhausted_budget_never_starts_another_provider(self):
        backend = load_backend()
        clock = [100.0]

        def run(*args, **kwargs):
            clock[0] += 30
            return {"ok": False, "returncode": 1, "reason": "quota"}

        with (mock.patch.object(backend.time, "monotonic", side_effect=lambda: clock[0]),
              mock.patch.object(backend, "run_aginti_provider_once", side_effect=run) as call):
            result = self.chain(backend)
        self.assertEqual(call.call_count, 1)
        self.assertTrue(result["provider_budget_exhausted"])
        self.assertEqual(result["returncode"], 1)  # preserve the actual first refusal

    def test_missing_session_with_progress_or_permission_cannot_start_fresh(self):
        backend = load_backend()
        for extra in ({"tool_activity": True}, {"reason": "permission_required"}):
            responses = [
                {"ok": False, "returncode": 1, "reason": "quota"},
                {"ok": False, "returncode": 1, "thread_id": "sample",
                 "stderr_tail": "no saved session found", **extra},
            ]
            with self.subTest(extra=extra):
                with mock.patch.object(backend, "run_aginti_provider_once", side_effect=responses) as call:
                    result = self.chain(backend)
                self.assertFalse(result["ok"])
                self.assertEqual(call.call_count, 2)

    def test_context_recovery_cannot_reset_the_turn_deadline(self):
        backend = load_backend()
        clock = [100.0]

        def run(*args, **kwargs):
            clock[0] += 31
            return {"ok": False, "returncode": 1, "thread_id": "old",
                    "stderr_tail": "maximum context length exceeded"}

        with tempfile.TemporaryDirectory() as tmp:
            with (mock.patch.object(backend, "AGINTI_SESSION_DIR", Path(tmp)),
                  mock.patch.object(backend, "read_aginti_session_id", return_value="old"),
                  mock.patch.object(backend, "aginti_session_context_oversized", return_value=False),
                  mock.patch.object(backend, "aginti_durable_session_exists", return_value=False),
                  mock.patch.object(backend.time, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(backend, "run_aginti_provider_chain", side_effect=run) as call):
                result = backend.run_aginti_session(
                    "task", chat_name="isolated-test", role="worker", model="aginti",
                    reasoning_effort="low", sandbox="workspace-write", timeout_seconds=30,
                    workdir=Path(tmp), backend_config={},
                )
        self.assertEqual(call.call_count, 1)
        self.assertFalse(result.get("context_session_recovered", False))

    def test_timeout_keeps_partial_machine_evidence_but_never_becomes_success(self):
        backend = load_backend()
        partial = json.dumps({"sessionId": "sample", "ok": True, "result": "saved",
                              "tool_activity": True, "execution_started": True}).encode()
        with (mock.patch.object(backend, "resolve_command_executable", return_value=sys.executable),
              mock.patch.object(backend, "run_process_group", side_effect=subprocess.TimeoutExpired(
                  ["fake"], 1, output=partial, stderr=b"partial diagnostic"))):
            result = backend.run_aginti_provider_once(
                "task", chat_name="isolated-test", role="worker", model="aginti",
                reasoning_effort="low", sandbox="workspace-write", timeout_seconds=1,
                workdir=Path(tempfile.gettempdir()), backend_config={}, provider="deepseek",
                new_session_id="sample",
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["returncode"], 124)
        self.assertTrue(result["tool_activity"])
        self.assertEqual(result["partial_stdout_bytes"], len(partial))
        self.assertIn("partial diagnostic", result["stderr_tail"])
        self.assertEqual(result["stdout_tail"], "")
        self.assertEqual(backend.aginti_provider_retry_mode(result), "resume_durable_state")

    def test_permission_failure_with_quota_words_cannot_change_provider(self):
        backend = load_backend()
        for code in (1, 124):
            result = {"ok": False, "returncode": code, "thread_id": "sample",
                      "reason": "permission_required", "stderr_tail": "cannot read quota report"}
            with self.subTest(code=code):
                self.assertEqual(backend.classify_backend_failure(result), "permission_required")
                self.assertEqual(backend.aginti_provider_retry_mode(result), "")

    def test_timeout_bytes_hash_is_not_of_replacement_decoded_text(self):
        backend = load_backend()
        raw = b"partial\xffoutput"
        with (mock.patch.object(backend, "resolve_command_executable", return_value=sys.executable),
              mock.patch.object(backend, "run_process_group", side_effect=subprocess.TimeoutExpired(
                  ["fake"], 1, output=raw))):
            result = backend.run_aginti_provider_once(
                "task", chat_name="isolated-test", role="worker", model="aginti",
                reasoning_effort="low", sandbox="workspace-write", timeout_seconds=1,
                workdir=Path(tempfile.gettempdir()), backend_config={}, provider="deepseek",
            )
        self.assertEqual(result["partial_stdout_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(result["partial_stdout_bytes"], len(raw))

    def test_missing_execution_metadata_is_unknown_not_proof_of_no_tools(self):
        backend = load_backend()
        summary = backend.summarize_attempt({"backend": "aginti"}, {"ok": False, "returncode": 1})
        self.assertFalse(summary["execution_evidence_known"])
        self.assertEqual(backend.aginti_machine_metadata('{"tool_activity":"false"}'), {"reason": ""})

    def test_saved_worker_quota_failure_never_replays_the_whole_request(self):
        backend = load_backend()
        responses = [
            {"ok": False, "thread_id": "sample", "returncode": 1, "reason": "quota"},
            {"ok": True, "thread_id": "sample", "returncode": 0, "message": "done"},
        ]
        with (mock.patch.object(backend, "aginti_durable_session_exists", return_value=True),
              mock.patch.object(backend, "run_aginti_provider_once", side_effect=responses) as call):
            result = self.chain(backend)
        self.assertTrue(result["ok"])
        self.assertTrue(call.call_args_list[1].kwargs["resume_checkpoint"])
        self.assertEqual(result["provider_attempts"][0]["retry_mode"], "resume_durable_state")

    def test_worker_context_rotation_does_not_discard_existing_tool_state(self):
        backend = load_backend()
        with tempfile.TemporaryDirectory() as tmp:
            with (mock.patch.object(backend, "AGINTI_SESSION_DIR", Path(tmp)),
                  mock.patch.object(backend, "read_aginti_session_id", return_value="sample"),
                  mock.patch.object(backend, "aginti_session_context_oversized", return_value=True),
                  mock.patch.object(backend, "aginti_durable_session_exists", return_value=False),
                  mock.patch.object(backend, "clear_aginti_session_id") as clear,
                  mock.patch.object(backend, "run_aginti_provider_chain", return_value={
                      "ok": False, "thread_id": "sample", "returncode": 1,
                      "tool_activity": True, "reason": "context window exceeded",
                  }) as call):
                result = backend.run_aginti_session(
                    "task", chat_name="isolated-test", role="worker", model="aginti",
                    reasoning_effort="low", sandbox="workspace-write", timeout_seconds=30,
                    workdir=Path(tmp), backend_config={},
                )
        self.assertFalse(result["ok"])
        clear.assert_not_called()
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.kwargs["previous_id"], "sample")

    def test_real_subprocess_handoff_keeps_large_quoted_prompt_on_stdin(self):
        backend = load_backend()
        prompt = "Return one strict JSON object and no prose\n" + "Exact 'quote' $(not-a-command) 中文\n" * 6000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "fake-agent.py"
            script.write_text(
                "#!" + sys.executable + "\n"
                "import json,pathlib,sys\n"
                "prompt=sys.stdin.read()\n"
                "provider=sys.argv[sys.argv.index('--provider')+1]\n"
                "with pathlib.Path('calls.jsonl').open('a') as f: f.write(json.dumps({'provider':provider,'prompt':prompt})+'\\n')\n"
                "session=sys.argv[sys.argv.index('--session-id')+1] if '--session-id' in sys.argv else sys.argv[2]\n"
                "payload={'ok':False,'sessionId':session,'reason':'DeepSeek API key is not configured'} if provider=='deepseek' else "
                "{'ok':True,'sessionId':session,'result':json.dumps({'message':'exact answer','files':[]})}\n"
                "print(json.dumps(payload))\n"
                "sys.exit(0 if payload['ok'] else 1)\n"
            )
            script.chmod(0o700)
            with mock.patch.dict(os.environ, {}, clear=True):
                result = self.chain(backend, prompt=prompt, workdir=root, backend_config={
                    "command": str(script), "wrap_prompt": False,
                    "provider_chain": ["deepseek", "localllm"],
                })
            rows = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
        self.assertTrue(result["ok"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["prompt"], prompt)
        self.assertIn(prompt, rows[1]["prompt"])
        self.assertEqual(json.loads(result["message"])["message"], "exact answer")

    def test_quota_after_execution_is_checkpoint_only_not_request_replay(self):
        backend = load_backend()
        for key in ("tool_activity", "execution_started"):
            result = {"ok": False, "returncode": 1, "thread_id": "sample",
                      "reason": "quota", key: True}
            with self.subTest(key=key):
                self.assertEqual(backend.aginti_provider_retry_mode(result), "resume_durable_state")

    def test_pending_tool_call_rejects_even_matching_goal_checkpoint(self):
        backend = load_backend()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = "sample"
            saved = root / "states" / session
            saved.mkdir(parents=True)
            pointer = root / ".aginti-sessions" / session / "session.json"
            pointer.parent.mkdir(parents=True)
            pointer.write_text(json.dumps({"sessionId": session, "commandCwd": str(root),
                                           "sessionDir": str(saved)}))
            state = {"sessionId": session, "goal": "task", "meta": {}, "messages": [
                {"role": "assistant", "tool_calls": [{"id": "write-1", "function": {"name": "write_file"}}]}
            ]}
            path = saved / "state.json"
            path.write_text(json.dumps(state))
            self.assertFalse(backend.aginti_durable_session_exists(session, workdir=root, expected_goal="task"))
            # A durable result closes the uncertainty; no new request is replayed.
            state["messages"].append({"role": "tool", "tool_call_id": "write-1", "content": "saved"})
            path.write_text(json.dumps(state))
            self.assertTrue(backend.aginti_durable_session_exists(session, workdir=root, expected_goal="task"))
            for malformed in ([], "bad metadata", 7):
                state["meta"] = malformed or [1]
                path.write_text(json.dumps(state))
                self.assertFalse(backend.aginti_durable_session_exists(session, workdir=root, expected_goal="task"))

    @unittest.skipUnless(sys.platform == "linux", "Linux owned process-group regression")
    def test_wrapper_exit_does_not_leave_a_term_ignoring_child_holding_pipes(self):
        sessions = load_sessions()
        child = "import os,signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print(os.getpid(),flush=True); time.sleep(60)"
        # Adopt and reap only these fixture grandchildren; do not depend on the
        # workstation's PID1 to collect zombies. Restore the test process flag.
        libc = ctypes.CDLL(None)
        prior = ctypes.c_int()
        if libc.prctl(37, ctypes.byref(prior), 0, 0, 0) or libc.prctl(36, 1, 0, 0, 0):
            self.skipTest("child subreaper unavailable")
        try:
            for wrapper_exits in (True, False):
                code = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c'," + repr(child) + "]); "
                code += "sys.exit(0)" if wrapper_exits else "time.sleep(60)"
                started = time.monotonic()
                with self.subTest(wrapper_exits=wrapper_exits):
                    with self.assertRaises(subprocess.TimeoutExpired) as raised:
                        sessions.run_process_group([sys.executable, "-c", code], input=None,
                                                   cwd=Path(tempfile.gettempdir()), timeout=0.5, env=os.environ.copy())
                    self.assertLess(time.monotonic() - started, 5)
                    pid = int(raised.exception.output.strip())
                    reaped = False
                    try:
                        deadline = time.monotonic() + 1
                        while time.monotonic() < deadline:
                            waited, _status = os.waitpid(pid, os.WNOHANG)
                            if waited == pid:
                                reaped = True
                                break
                            time.sleep(0.01)
                        self.assertTrue(reaped, "owned fixture grandchild survived cleanup")
                    finally:
                        if not reaped:
                            os.kill(pid, 9)
                            os.waitpid(pid, 0)
        finally:
            libc.prctl(36, prior.value, 0, 0, 0)


if __name__ == "__main__":
    unittest.main()
