from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "agentic_tools" / "wechat_gui_agent" / "scripts"
SCRIPT = SCRIPTS / "wechat_agent_backend.py"


def load_backend():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("wechat_agent_backend_for_tests", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class WeChatAgentBackendTests(unittest.TestCase):
    def test_worker_fallback_keeps_policy_deadline_unless_role_explicitly_overrides(self) -> None:
        backend = load_backend()
        config = {"timeout_seconds": 120}
        for budget in (300, 600, 1200):
            self.assertEqual(backend.configured_timeout(config, "worker", budget), budget)
        self.assertEqual(backend.configured_timeout(config, "route", 30), 120)
        self.assertEqual(backend.configured_timeout(
            {**config, "worker_timeout_seconds": 90}, "worker", 600,
        ), 90)

    def test_generic_fallback_timeout_cannot_extend_monitor_turns(self) -> None:
        backend = load_backend()
        for role in ("route", "fast", "completion_audit", "completion-audit"):
            with self.subTest(role=role):
                self.assertEqual(backend.configured_timeout({"timeout_seconds": 120}, role, 25, failover=True), 25)
                self.assertEqual(backend.configured_timeout({"timeout_seconds": 10}, role, 25, failover=True), 10)
                self.assertEqual(backend.configured_timeout({f"{role}_timeout_seconds": 40}, role, 25, failover=True), 40)

    def test_worker_json_cannot_wrap_internal_guard_feedback_as_a_reply(self) -> None:
        backend = load_backend()
        prompt = "Return one strict JSON object and no prose"
        for field in ("message", "confirmation"):
            payload = {"message": "", "confirmation": "", "files": []}
            payload[field] = (
                "CHATT: private runtime - No actionable state or artifact found. "
                "Requested task not resumable without additional input."
            )
            with self.subTest(field=field):
                self.assertEqual(backend.aginti_result_contract_error(
                    json.dumps(payload), expected_prompt=prompt,
                ), "internal_runtime_report_rejected")
        self.assertEqual(backend.aginti_result_contract_error(
            json.dumps({"message": "文章讨论如何找到第一个客户。", "files": [], "confirmation": ""}),
            expected_prompt=prompt,
        ), "")

    def test_backend_failure_classification_preserves_actionable_aginti_reasons(self) -> None:
        backend = load_backend()

        self.assertEqual(
            backend.classify_backend_failure(
                {"ok": False, "stderr_tail": "session stopped: permission_required"}
            ),
            "permission_required",
        )
        self.assertEqual(
            backend.classify_backend_failure(
                {"ok": False, "stderr_tail": "reason=model_did_not_execute"}
            ),
            "model_did_not_execute",
        )
        self.assertEqual(
            backend.classify_backend_failure(
                {
                    "ok": False,
                    "message": "",
                    "returncode": 1,
                    "execution_started": True,
                    "tool_activity": False,
                }
            ),
            "empty",
        )

    def test_aginti_normal_worker_can_use_explicit_host_workspace(self) -> None:
        backend = load_backend()
        args = backend.aginti_sandbox_args(
            role="worker",
            sandbox="danger-full-access",
            backend_config={
                "permission_mode": "normal",
                "sandbox_mode": "host",
                "allow_host_workspace": True,
            },
        )
        self.assertEqual(
            args,
            ["--permission-mode", "normal", "--sandbox-mode", "host"],
        )

    def test_aginti_host_workspace_requires_explicit_allowance(self) -> None:
        backend = load_backend()
        args = backend.aginti_sandbox_args(
            role="worker",
            sandbox="danger-full-access",
            backend_config={"permission_mode": "normal", "sandbox_mode": "host"},
        )
        self.assertEqual(
            args,
            ["--permission-mode", "normal", "--sandbox-mode", "docker-workspace"],
        )

    def test_under_five_percent_quota_prefers_spark_for_cached_turn(self) -> None:
        backend = load_backend()
        calls: list[dict[str, object]] = []
        with (
            mock.patch.object(
                backend,
                "current_codex_quota_status",
                return_value={"ok": True, "remaining_percent": 4.9},
            ),
            mock.patch.object(
                backend,
                "run_codex_session",
                side_effect=lambda prompt, **kwargs: (
                    calls.append(kwargs)
                    or {"ok": True, "message": "spark response", "thread_id": "spark"}
                ),
            ),
        ):
            result = backend.run_agent_session(
                "hello",
                backend="codex",
                chat_name="EchoMind",
                role="route",
                model="gpt-5.6-sol",
                reasoning_effort="medium",
                sandbox="read-only",
                timeout_seconds=30,
                workdir=ROOT,
                backend_config={"codex": {"reserve_enabled": False}},
            )

        self.assertTrue(result["ok"])
        self.assertEqual(calls[0]["model"], "gpt-5.3-codex-spark")
        self.assertEqual(calls[0]["reasoning_effort"], "low")
        self.assertEqual(result["backend_attempts"][0]["model"], "gpt-5.3-codex-spark")

    def test_reserve_policy_does_not_switch_model_at_low_regular_percentage(self) -> None:
        backend = load_backend()
        with mock.patch.object(backend, "current_codex_quota_status") as probe:
            selected = backend.quota_aware_codex_preference(
                backend="codex", model="gpt-6-astra", reasoning_effort="low",
                role="route", backend_config={"codex": {"reserve_enabled": True}},
            )
        self.assertEqual(selected, ("gpt-6-astra", "low", None))
        probe.assert_not_called()

    def test_low_quota_preference_is_strict_cache_only_and_keeps_five_percent(self) -> None:
        backend = load_backend()
        with mock.patch.object(backend, "current_codex_quota_status", return_value={"ok": False}):
            unchanged = backend.quota_aware_codex_preference(
                backend="codex",
                model="gpt-5.6-sol",
                reasoning_effort="medium",
                role="worker",
                backend_config={"codex": {"reserve_enabled": False}},
            )
        self.assertEqual(unchanged, ("gpt-5.6-sol", "medium", None))
        with mock.patch.object(
            backend,
            "current_codex_quota_status",
            return_value={"ok": True, "remaining_percent": 5.0},
        ) as quota:
            threshold = backend.quota_aware_codex_preference(
                backend="codex",
                model="gpt-5.6-sol",
                reasoning_effort="low",
                role="fast",
                backend_config={"codex": {"reserve_enabled": False}},
            )
        self.assertEqual(threshold, ("gpt-5.6-sol", "low", None))
        self.assertFalse(quota.call_args.kwargs["refresh"])

    def test_under_five_percent_quota_applies_to_worker_turns(self) -> None:
        backend = load_backend()
        with mock.patch.object(
            backend,
            "current_codex_quota_status",
            return_value={"ok": True, "remaining_percent": 4.0},
        ):
            selected = backend.quota_aware_codex_preference(
                backend="codex",
                model="gpt-5.6-sol",
                reasoning_effort="medium",
                role="worker",
                backend_config={"codex": {"reserve_enabled": False}},
            )

        self.assertEqual(selected[0], "gpt-5.3-codex-spark")
        self.assertEqual(selected[1], "low")
        self.assertEqual(selected[2]["threshold_percent"], 5.0)

    def test_quota_selected_spark_falls_through_to_aginti(self) -> None:
        backend = load_backend()
        next_attempt = backend.next_backend_attempt(
            {
                "backend": "codex",
                "model": "gpt-5.3-codex-spark",
                "reasoning_effort": "low",
                "role": "worker",
                "timeout_seconds": 60,
                "quota_preference": {
                    "reason": "normal_codex_quota_below_threshold",
                },
            },
            {
                "ok": False,
                "returncode": 1,
                "stderr_tail": "quota exceeded",
            },
            backend_config={
                "agent_fallbacks": {
                    "fallback_to_aginti": True,
                },
                "_backends": {
                    "aginti": {
                        "model": "aginti-auto",
                        "reasoning_effort": "low",
                    }
                },
            },
        )

        self.assertIsNotNone(next_attempt)
        self.assertEqual(next_attempt["backend"], "aginti")
        self.assertEqual(next_attempt["fallback_reason"], "codex_quota")

    def test_unknown_preferred_model_retries_configured_codex_fallback(self) -> None:
        backend = load_backend()
        calls: list[dict[str, object]] = []
        original = backend.run_codex_session
        try:
            def fake_run_codex_session(prompt: str, **kwargs: object) -> dict[str, object]:
                calls.append(kwargs)
                if len(calls) == 1:
                    return {"ok": False, "message": "Unknown model: auto-code-review", "returncode": 1}
                return {"ok": True, "message": "recovered", "thread_id": "fallback-thread"}
            backend.run_codex_session = fake_run_codex_session
            result = backend.run_agent_session(
                "hello",
                backend="codex",
                chat_name="EchoMind",
                role="fast",
                model="auto-code-review",
                reasoning_effort="low",
                sandbox="read-only",
                timeout_seconds=30,
                workdir=ROOT,
                backend_config={"agent_fallbacks": {"fallback_to_aginti": False}},
                fallback_model="gpt-5.6-sol",
                fallback_reasoning_effort="low",
            )
        finally:
            backend.run_codex_session = original
        self.assertTrue(result["ok"])
        self.assertEqual(calls[1]["model"], "gpt-5.6-sol")
    def test_select_backend_uses_shared_primary_and_accepts_aliases(self) -> None:
        backend = load_backend()

        self.assertEqual(backend.select_agent_backend({}), "codex")
        self.assertEqual(backend.select_agent_backend({"agent_backend": "codex-cli"}), "codex")
        self.assertEqual(backend.select_agent_backend({"agent_backend": "claude-code"}), "claude")
        self.assertEqual(backend.select_agent_backend({"agent_backend": "agintiflow"}), "aginti")
        self.assertEqual(backend.select_agent_backend({"agent_backend": "unknown"}), "codex")

    def test_agent_context_model_uses_smallest_active_aginti_provider_window(self) -> None:
        backend = load_backend()
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "model-policy.json"
            policy.write_text(
                json.dumps(
                    {
                        "aginti": {
                            "provider_models": {
                                "deepseek": "deepseek-large",
                                "localllm": "local-small",
                            }
                        },
                        "memory": {
                            "context_window_tokens": {
                                "deepseek-large": 65536,
                                "local-small": 32768,
                                "default": 32768,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(backend, "MODEL_POLICY_PATH", policy):
                selected = backend.agent_context_model(
                    "aginti",
                    "gpt-5.6-sol",
                    backend_config={"provider_chain": ["deepseek", "localllm"]},
                )

        self.assertEqual(selected, "local-small")
        self.assertEqual(
            backend.agent_context_model("codex", "gpt-5.6-sol"),
            "gpt-5.6-sol",
        )

    def test_aginti_provider_model_uses_effort_tier_and_preserves_explicit_model(self) -> None:
        backend = load_backend()
        config = {
            "provider_models": {"localllm": "localllm-fast"},
            "provider_models_by_effort": {
                "localllm": {
                    "low": "localllm-fast",
                    "medium": "localllm-deep",
                    "high": "localllm-deep",
                    "xhigh": "localllm-deep",
                }
            },
        }

        self.assertEqual(
            backend.aginti_provider_model(
                "localllm",
                requested_model="provider-default",
                reasoning_effort="low",
                backend_config=config,
            ),
            "localllm-fast",
        )
        self.assertEqual(
            backend.aginti_provider_model(
                "localllm",
                requested_model="provider-default",
                reasoning_effort="high",
                backend_config=config,
            ),
            "localllm-deep",
        )
        self.assertEqual(
            backend.aginti_provider_model(
                "localllm",
                requested_model="localllm-special",
                reasoning_effort="high",
                backend_config=config,
            ),
            "localllm-special",
        )

    def test_backend_config_inherits_effort_aware_provider_policy(self) -> None:
        backend = load_backend()
        with tempfile.TemporaryDirectory() as tmp:
            policy_path = Path(tmp) / "model-policy.json"
            policy_path.write_text(
                json.dumps(
                    {
                        "aginti": {
                            "provider_models_by_effort": {
                                "localllm": {"medium": "localllm-deep"}
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(backend, "MODEL_POLICY_PATH", policy_path):
                selected = backend.backend_specific_config(
                    {"aginti": {"provider_chain": ["localllm"]}},
                    "aginti",
                    primary_backend="aginti",
                )

        self.assertEqual(
            selected["provider_models_by_effort"]["localllm"]["medium"],
            "localllm-deep",
        )

    def test_emergency_codex_cutover_overrides_stored_backend_and_fallback(self) -> None:
        backend = load_backend()
        with mock.patch.dict(
            os.environ,
            {
                "WECHAT_AGENT_FORCE_BACKEND": "codex",
                "WECHAT_AGENT_FORCE_DISABLE_AGINTI": "1",
            },
            clear=False,
        ):
            self.assertEqual(
                backend.select_agent_backend({"agent_backend": "aginti"}),
                "codex",
            )
            self.assertFalse(
                backend.fallback_to_aginti_enabled(
                    {"agent_fallbacks": {"fallback_to_aginti": True}}
                )
            )

    def test_operator_environment_enables_aginti_fallback_over_task_default(self) -> None:
        backend = load_backend()
        with mock.patch.dict(
            os.environ,
            {
                "WECHAT_AGENT_FALLBACK_TO_AGINTI": "1",
                "WECHAT_AGENT_FORCE_DISABLE_AGINTI": "",
            },
            clear=False,
        ):
            self.assertTrue(
                backend.fallback_to_aginti_enabled(
                    {"agent_fallbacks": {"fallback_to_aginti": False}}
                )
            )

    def test_operator_environment_enables_timeout_fallback_over_task_default(self) -> None:
        backend = load_backend()
        with mock.patch.dict(
            os.environ,
            {"WECHAT_AGENT_FALLBACK_ON_TIMEOUT": "1"},
            clear=False,
        ):
            self.assertTrue(
                backend.fallback_on_timeout_enabled(
                    {"agent_fallbacks": {"fallback_on_timeout": False}}
                )
            )

    def test_codex_backend_delegates_to_existing_session_runner(self) -> None:
        backend = load_backend()
        calls: list[dict[str, object]] = []
        original = backend.run_codex_session
        try:
            def fake_run_codex_session(prompt: str, **kwargs: object) -> dict[str, object]:
                calls.append({"prompt": prompt, **kwargs})
                return {"ok": True, "message": "ok", "thread_id": "codex-thread"}

            backend.run_codex_session = fake_run_codex_session
            result = backend.run_agent_session(
                "hello",
                backend="codex",
                chat_name="EchoMind",
                role="fast",
                model="gpt-5.5",
                reasoning_effort="low",
                sandbox="read-only",
                timeout_seconds=30,
                workdir=ROOT,
            )
        finally:
            backend.run_codex_session = original

        self.assertTrue(result["ok"])
        self.assertEqual(result["backend"], "codex")
        self.assertEqual(calls[0]["chat_name"], "EchoMind")
        self.assertEqual(calls[0]["role"], "fast")

    def test_spark_quota_falls_back_to_codex_56_sol_low(self) -> None:
        backend = load_backend()
        calls: list[dict[str, object]] = []
        original = backend.run_codex_session
        try:
            def fake_run_codex_session(prompt: str, **kwargs: object) -> dict[str, object]:
                calls.append({"prompt": prompt, **kwargs})
                if len(calls) == 1:
                    return {
                        "ok": False,
                        "message": "Quota exceeded for gpt-5.3-codex-spark.",
                        "thread_id": "",
                        "returncode": 1,
                        "stderr_tail": "quota exceeded",
                    }
                return {"ok": True, "message": "CHAT: recovered", "thread_id": "codex-56-sol"}

            backend.run_codex_session = fake_run_codex_session
            result = backend.run_agent_session(
                "hello",
                backend="codex",
                chat_name="EchoMind",
                role="route",
                model="gpt-5.3-codex-spark",
                reasoning_effort="high",
                sandbox="read-only",
                timeout_seconds=30,
                workdir=ROOT,
                backend_config={"agent_fallbacks": {"fallback_to_aginti": False}},
            )
        finally:
            backend.run_codex_session = original

        self.assertTrue(result["ok"])
        self.assertEqual(result["backend"], "codex")
        self.assertEqual(result["model"], "gpt-5.6-sol")
        self.assertTrue(result["backend_fallback_used"])
        self.assertEqual(calls[0]["model"], "gpt-5.3-codex-spark")
        self.assertEqual(calls[0]["reasoning_effort"], "high")
        self.assertEqual(calls[1]["model"], "gpt-5.6-sol")
        self.assertEqual(calls[1]["reasoning_effort"], "low")

    def test_codex_quota_falls_back_to_aginti_after_56_sol_low(self) -> None:
        backend = load_backend()
        codex_calls: list[dict[str, object]] = []
        aginti_calls: list[dict[str, object]] = []
        original_codex = backend.run_codex_session
        original_aginti = backend.run_aginti_session
        try:
            def fake_run_codex_session(prompt: str, **kwargs: object) -> dict[str, object]:
                codex_calls.append({"prompt": prompt, **kwargs})
                return {
                    "ok": False,
                    "message": "rate limit quota",
                    "thread_id": "",
                    "returncode": 1,
                    "stderr_tail": "rate limit quota",
                }

            def fake_run_aginti_session(prompt: str, **kwargs: object) -> dict[str, object]:
                aginti_calls.append({"prompt": prompt, **kwargs})
                return {"ok": True, "message": "CHAT: handled by aginti", "thread_id": "", "returncode": 0}

            backend.run_codex_session = fake_run_codex_session
            backend.run_aginti_session = fake_run_aginti_session
            result = backend.run_agent_session(
                "hello",
                backend="codex",
                chat_name="懒人科研",
                role="worker",
                model="gpt-5.3-codex-spark",
                reasoning_effort="high",
                sandbox="read-only",
                timeout_seconds=30,
                workdir=ROOT,
                backend_config={
                    "_backends": {"aginti": {"model": "aginti-auto", "reasoning_effort": "low"}},
                    "agent_fallbacks": {
                        "fallback_to_aginti": True,
                        "purchased_credit_retry": False,
                    },
                },
            )
        finally:
            backend.run_codex_session = original_codex
            backend.run_aginti_session = original_aginti

        self.assertTrue(result["ok"])
        self.assertEqual(result["backend"], "aginti")
        self.assertEqual(result["message"], "CHAT: handled by aginti")
        self.assertTrue(result["backend_fallback_used"])
        self.assertEqual([call["model"] for call in codex_calls], ["gpt-5.3-codex-spark", "gpt-5.6-sol"])
        self.assertEqual(len(aginti_calls), 1)
        self.assertEqual(result["backend_attempts"][-1]["backend"], "aginti")

    def test_empty_spark_response_falls_back_to_codex_56_sol_low(self) -> None:
        backend = load_backend()
        calls: list[dict[str, object]] = []
        original = backend.run_codex_session
        try:
            def fake_run_codex_session(prompt: str, **kwargs: object) -> dict[str, object]:
                calls.append({"prompt": prompt, **kwargs})
                if len(calls) == 1:
                    return {"ok": True, "message": "", "thread_id": "spark-thread", "returncode": 0}
                return {"ok": True, "message": "CHAT: recovered from empty output", "thread_id": "sol-thread"}

            backend.run_codex_session = fake_run_codex_session
            result = backend.run_agent_session(
                "hello",
                backend="codex",
                chat_name="EchoMind",
                role="route",
                model="gpt-5.3-codex-spark",
                reasoning_effort="high",
                sandbox="read-only",
                timeout_seconds=30,
                workdir=ROOT,
                backend_config={"agent_fallbacks": {"fallback_to_aginti": False}},
            )
        finally:
            backend.run_codex_session = original

        self.assertTrue(result["ok"])
        self.assertEqual([call["model"] for call in calls], ["gpt-5.3-codex-spark", "gpt-5.6-sol"])
        self.assertEqual(result["backend_attempts"][0]["failure_kind"], "empty")

    def test_tool_activity_blocks_cross_backend_replay(self) -> None:
        backend = load_backend()
        attempt = {
            "backend": "codex",
            "model": "gpt-5.6-sol",
            "reasoning_effort": "medium",
            "sandbox": "danger-full-access",
            "timeout_seconds": 60,
            "role": "worker",
        }
        result = {
            "ok": False,
            "message": "",
            "returncode": 124,
            "stderr_tail": "timeout",
            "tool_activity": True,
        }

        self.assertIsNone(
            backend.next_backend_attempt(
                attempt,
                result,
                backend_config={
                    "agent_fallbacks": {
                        "fallback_to_aginti": True,
                        "fallback_on_timeout": True,
                    }
                },
            )
        )

    def test_safe_readonly_tool_activity_can_fall_back_after_timeout(self) -> None:
        backend = load_backend()
        attempt = {
            "backend": "codex",
            "model": "gpt-5.6-sol",
            "reasoning_effort": "medium",
            "sandbox": "danger-full-access",
            "timeout_seconds": 60,
            "role": "worker",
        }
        result = {
            "ok": False,
            "message": "",
            "returncode": 124,
            "stderr_tail": "failed to connect to websocket",
            "execution_started": True,
            "tool_activity": True,
        }

        config = {
            "agent_fallbacks": {
                "fallback_to_aginti": True,
                "fallback_on_timeout": True,
                "fallback_after_readonly_tool_activity": True,
            }
        }
        self.assertIsNone(backend.next_backend_attempt(attempt, result, backend_config=config))
        attempt["sandbox"] = "read-only"
        self.assertIsNone(backend.next_backend_attempt(attempt, result, backend_config=config))
        result["tool_activity_read_only"] = True
        next_attempt = backend.next_backend_attempt(
            attempt,
            result,
            backend_config=config,
        )

        self.assertIsNotNone(next_attempt)
        self.assertEqual(next_attempt["backend"], "aginti")
        self.assertEqual(next_attempt["fallback_reason"], "codex_timeout")

    def test_codex_timeout_falls_back_to_aginti_when_enabled(self) -> None:
        backend = load_backend()
        codex_calls: list[dict[str, object]] = []
        aginti_calls: list[dict[str, object]] = []
        original_codex = backend.run_codex_session
        original_aginti = backend.run_aginti_session
        try:
            def fake_run_codex_session(prompt: str, **kwargs: object) -> dict[str, object]:
                codex_calls.append({"prompt": prompt, **kwargs})
                return {
                    "ok": False,
                    "message": "Codex failed: timed out before completing the turn.",
                    "thread_id": "",
                    "returncode": 124,
                    "stderr_tail": "timeout",
                }

            def fake_run_aginti_session(prompt: str, **kwargs: object) -> dict[str, object]:
                aginti_calls.append({"prompt": prompt, **kwargs})
                return {"ok": True, "message": "CHAT: handled after timeout", "thread_id": "", "returncode": 0}

            backend.run_codex_session = fake_run_codex_session
            backend.run_aginti_session = fake_run_aginti_session
            result = backend.run_agent_session(
                "hello",
                backend="codex",
                chat_name="EchoMind",
                role="fast",
                model="gpt-5.3-codex-spark",
                reasoning_effort="high",
                sandbox="read-only",
                timeout_seconds=30,
                workdir=ROOT,
                backend_config={
                    "_backends": {"aginti": {"model": "aginti-auto", "reasoning_effort": "low"}},
                    "agent_fallbacks": {
                        "fallback_to_aginti": True,
                        "fallback_on_timeout": True,
                    },
                },
            )
        finally:
            backend.run_codex_session = original_codex
            backend.run_aginti_session = original_aginti

        self.assertTrue(result["ok"])
        self.assertEqual(result["backend"], "aginti")
        self.assertEqual(result["message"], "CHAT: handled after timeout")
        self.assertTrue(result["backend_fallback_used"])
        self.assertEqual(len(codex_calls), 1)
        self.assertEqual(len(aginti_calls), 1)
        self.assertEqual(result["backend_attempts"][0]["failure_kind"], "timeout")
        self.assertEqual(result["backend_attempts"][-1]["backend"], "aginti")

    def test_fast_role_rejects_generic_aginti_execution_evidence_refusal(self) -> None:
        backend = load_backend()
        refusal = (
            "I could not verify that the requested action was executed, so I "
            "stopped instead of claiming success. Missing evidence categories: "
            "file, command, artifact, browser, visual, publish. Retry with an "
            "enabled execution tool or resolve the reported environment blocker."
        )
        with (
            mock.patch.object(
                backend,
                "run_codex_session",
                return_value={
                    "ok": False,
                    "message": "Codex timed out",
                    "returncode": 124,
                    "stderr_tail": "timeout",
                },
            ),
            mock.patch.object(
                backend,
                "run_aginti_session",
                return_value={
                    "ok": True,
                    "message": refusal,
                    "thread_id": "",
                    "returncode": 0,
                },
            ),
        ):
            result = backend.run_agent_session(
                "Answer this ordinary memo naturally.",
                backend="codex",
                chat_name="MEMO写作—外语—挣钱",
                role="fast",
                model="gpt-5.6-sol",
                reasoning_effort="low",
                sandbox="read-only",
                timeout_seconds=25,
                workdir=ROOT,
                backend_config={
                    "agent_fallbacks": {
                        "fallback_to_aginti": True,
                        "fallback_on_timeout": True,
                    },
                },
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["message"], "")
        self.assertEqual(
            result["reason"],
            "invalid_conversational_evidence_refusal",
        )
        self.assertEqual(result["backend_attempts"][-1]["failure_kind"], "empty")

    def test_worker_role_preserves_real_execution_evidence_blocker(self) -> None:
        backend = load_backend()
        refusal = (
            "I could not verify that the requested action was executed, so I "
            "stopped instead of claiming success. Missing evidence categories: "
            "file, command, artifact, browser, visual, publish. Retry with an "
            "enabled execution tool or resolve the reported environment blocker."
        )
        with mock.patch.object(
            backend,
            "run_aginti_session",
            return_value={
                "ok": True,
                "message": refusal,
                "thread_id": "",
                "returncode": 0,
            },
        ):
            result = backend.run_agent_session(
                "Create and verify the requested artifact.",
                backend="aginti",
                chat_name="MEMO写作—外语—挣钱",
                role="worker",
                model="aginti",
                reasoning_effort="medium",
                sandbox="danger-full-access",
                timeout_seconds=60,
                workdir=ROOT,
                backend_config={
                    "agent_fallbacks": {"fallback_to_aginti": False},
                },
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], refusal)

    def test_backend_session_banner_is_not_user_facing_content(self) -> None:
        backend = load_backend()

        self.assertEqual(backend.user_facing_backend_message("Session: web-agent-4a6d272a-b13d-4a16-ab2e-5fcdececdd12"), "")
        self.assertFalse(backend.backend_result_has_content({"message": "web-agent-4a6d272a-b13d-4a16-ab2e-5fcdececdd12"}))
        self.assertEqual(backend.user_facing_backend_message("CHAT: useful answer"), "CHAT: useful answer")

    def test_default_aginti_command_uses_strict_machine_chatops_mode(self) -> None:
        backend = load_backend()

        command = backend.aginti_command(
            model="aginti",
            role="fast",
            sandbox="read-only",
            backend_config={},
        )

        self.assertEqual(command[:4], ["aginti", "run", "--stdin", "--json"])
        self.assertIn("chatops", command)
        self.assertIn("--no-scs", command)
        self.assertIn("--no-shell", command)
        self.assertIn("--no-file-tools", command)
        self.assertIn("--no-mcp", command)
        self.assertIn("host", command)

    def test_named_route_role_stays_conversational_and_scopes_evidence(self) -> None:
        backend = load_backend()
        command = backend.aginti_command(
            model="aginti",
            role="route-context-v3",
            sandbox="read-only",
            backend_config={},
        )
        prompt = backend.aginti_prompt(
            "Return strict routing JSON.",
            chat_name="LabAgent",
            role="route-context-v3",
            model="aginti",
            reasoning_effort="low",
            sandbox="read-only",
            backend_config={},
        )

        self.assertIn("--no-shell", command)
        self.assertIn("--no-file-tools", command)
        self.assertIn('"mode":"chat-response"', prompt)
        self.assertIn("This turn is complete when you return the requested text", prompt)
        self.assertNotIn("For artifact work", prompt)

    def test_host_managed_content_role_uses_response_only_contract(self) -> None:
        backend = load_backend()
        for role in (
            "career_daily",
            "career_research",
            "career_research_repair",
            "daily_organizer",
            "daily_organizer_repair",
            "daily_organizer_editor",
            "daily_language_pdf",
            "daily_language_pdf_editor",
            "daily_language_pdf_repair",
        ):
            with self.subTest(role=role):
                command = backend.aginti_command(
                    model="aginti",
                    role=role,
                    sandbox="read-only",
                    backend_config={},
                )
                prompt = backend.aginti_prompt(
                    "Return the report body; the caller writes and compiles it.",
                    chat_name="career-daily-agent",
                    role=role,
                    model="aginti",
                    reasoning_effort="medium",
                    sandbox="read-only",
                    backend_config={},
                )

                self.assertEqual(command[command.index("--task-profile") + 1], "chatops")
                self.assertIn("--no-shell", command)
                self.assertIn("--no-file-tools", command)
                self.assertIn('"mode":"host-managed-response"', prompt)
                self.assertIn("only LaTeX body text when it asks for a LaTeX body", prompt)
                self.assertNotIn("For artifact work", prompt)

    def test_worker_role_defaults_to_general_aginti_profile(self) -> None:
        backend = load_backend()
        command = backend.aginti_command(
            model="aginti",
            role="worker",
            sandbox="danger-full-access",
            backend_config={},
        )

        self.assertEqual(command[command.index("--task-profile") + 1], "auto")
        self.assertNotIn("--no-shell", command)
        self.assertNotIn("--no-file-tools", command)
        self.assertEqual(command[command.index("--package-install-policy") + 1], "allow")
        self.assertIn("--approve-package-installs", command)

    def test_worker_prompt_adds_exact_task_evidence_scope(self) -> None:
        backend = load_backend()
        prompt = backend.aginti_prompt(
            "Create output/proof.txt and validate it with python3.",
            chat_name="LabAgent",
            role="worker",
            model="aginti",
            reasoning_effort="medium",
            sandbox="danger-full-access",
            backend_config={},
        )

        self.assertIn(
            'AGINTI_EVIDENCE_SCOPE_JSON: {"mode":"task","request":"Create output/proof.txt and validate it with python3."}',
            prompt,
        )

    def test_worker_prompt_scopes_evidence_to_request_and_artifact_root(self) -> None:
        backend = load_backend()
        prompt = backend.aginti_prompt(
            "Large worker manual mentioning browsers, publication, and unrelated gates.",
            chat_name="LabAgent",
            role="worker",
            model="aginti",
            reasoning_effort="medium",
            sandbox="danger-full-access",
            backend_config={
                "evidence_scope_request": "Create permission-smoke.txt and verify it.",
                "evidence_scope_artifact_root": "output/wechat_worker/smoke",
            },
        )

        scope_line = next(
            line
            for line in prompt.splitlines()
            if line.startswith("AGINTI_EVIDENCE_SCOPE_JSON:")
        )
        self.assertEqual(
            scope_line,
            'AGINTI_EVIDENCE_SCOPE_JSON: {"mode":"task","request":"Create permission-smoke.txt and verify it.","artifact_root":"output/wechat_worker/smoke"}',
        )
        self.assertNotIn("browsers", scope_line)
        self.assertNotIn("publication", scope_line)

    def test_worker_prompt_preserves_existing_bounded_evidence_scope(self) -> None:
        backend = load_backend()
        original = (
            'AGINTI_EVIDENCE_SCOPE_JSON: {"mode":"task","request":"Create the requested PDF."}\n'
            "Bounded task packet follows."
        )
        prompt = backend.aginti_prompt(
            original,
            chat_name="LabAgent",
            role="worker",
            model="aginti",
            reasoning_effort="medium",
            sandbox="danger-full-access",
            backend_config={},
        )

        self.assertEqual(prompt.count("AGINTI_EVIDENCE_SCOPE_JSON:"), 1)
        self.assertIn(original, prompt)

    def test_worker_can_explicitly_keep_package_setup_blocked(self) -> None:
        backend = load_backend()
        command = backend.aginti_command(
            model="aginti",
            role="worker",
            sandbox="danger-full-access",
            backend_config={"package_install_policy": "block"},
        )

        self.assertEqual(command[command.index("--package-install-policy") + 1], "block")
        self.assertNotIn("--approve-package-installs", command)

    def test_aginti_machine_command_cannot_override_managed_sandbox_args(self) -> None:
        backend = load_backend()

        command = backend.aginti_command(
            model="aginti",
            role="worker",
            sandbox="read-only",
            backend_config={
                "command": [
                    "aginti",
                    "run",
                    "--permission-mode",
                    "danger",
                    "--trusted-host-shell",
                    "--mcp",
                ],
                "args": [
                    "--sandbox-mode",
                    "host",
                    "--package-install-policy",
                    "allow",
                    "--allow-shell",
                    "--allow-file-tools",
                    "--allow-auxiliary-tools",
                    "--allow-wrappers",
                    "--scs",
                    "auto",
                    "--provider",
                    "deepseek",
                ],
            },
        )

        self.assertEqual(command.count("run"), 1)
        self.assertEqual(command[command.index("--permission-mode") + 1], "safe")
        self.assertEqual(command[command.index("--sandbox-mode") + 1], "docker-readonly")
        self.assertEqual(command[command.index("--package-install-policy") + 1], "block")
        self.assertIn("--no-scs", command)
        self.assertIn("--no-mcp", command)
        self.assertNotIn("danger", command)
        self.assertNotIn("--trusted-host-shell", command)
        self.assertNotIn("--allow-shell", command)
        self.assertNotIn("--allow-file-tools", command)
        self.assertNotIn("--allow-auxiliary-tools", command)
        self.assertNotIn("--allow-wrappers", command)
        self.assertEqual(command.count("--no-wrappers"), 1)
        self.assertIn("--provider", command)
        self.assertIn("deepseek", command)

    def test_default_aginti_run_uses_stdin_and_extracts_only_machine_result(self) -> None:
        backend = load_backend()
        completed = subprocess.CompletedProcess(
            ["aginti", "run", "--stdin", "--json"],
            0,
            stdout='{"ok":true,"sessionId":"test","result":"CHAT: actual answer","failed":false}',
            stderr="",
        )
        with (
            mock.patch.object(backend, "resolve_command_executable", return_value="aginti"),
            mock.patch.object(backend, "run_process_group", return_value=completed) as run,
        ):
            result = backend.run_aginti_session(
                "original prompt",
                chat_name="EchoMind",
                role="fast",
                model="aginti",
                reasoning_effort="low",
                sandbox="read-only",
                timeout_seconds=120,
                workdir=ROOT,
                reuse=False,
                backend_config={"wrap_prompt": False},
            )

        command = run.call_args.args[0]
        self.assertEqual(Path(command[0]).name, "aginti")
        self.assertEqual(command[1], "run")
        self.assertIn("--session-id", command)
        self.assertIn("--stdin", command)
        self.assertIn("--json", command)
        self.assertEqual(run.call_args.kwargs["input"], "original prompt")
        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], "CHAT: actual answer")
        self.assertEqual(result["message_source"], "machine_json")
        self.assertEqual(result["stdout_tail"], "")

    def test_stopped_aginti_machine_result_is_not_forwarded_to_chat(self) -> None:
        backend = load_backend()
        completed = subprocess.CompletedProcess(
            ["aginti", "run", "--stdin", "--json"],
            1,
            stdout=json.dumps(
                {
                    "ok": False,
                    "sessionId": "stopped-session",
                    "result": "I stopped safely instead of claiming completion.",
                    "stopped": True,
                    "failed": True,
                    "reason": "tool_contract_violation",
                }
            ),
            stderr="",
        )
        with (
            mock.patch.object(backend, "resolve_command_executable", return_value="aginti"),
            mock.patch.object(backend, "run_process_group", return_value=completed),
        ):
            result = backend.run_aginti_session(
                "original prompt",
                chat_name="EchoMind",
                role="fast",
                model="aginti",
                reasoning_effort="low",
                sandbox="read-only",
                timeout_seconds=120,
                workdir=ROOT,
                reuse=False,
                backend_config={"wrap_prompt": False, "provider_chain": ["deepseek"]},
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["message"], "")
        self.assertIn("tool_contract_violation", result["stderr_tail"])

    def test_aginti_reuses_one_private_session_per_chat_and_role(self) -> None:
        backend = load_backend()
        first = subprocess.CompletedProcess(
            ["aginti", "run"],
            0,
            stdout='{"ok":true,"sessionId":"web-agent-reused","result":"CHAT: first","failed":false}',
            stderr="",
        )
        second = subprocess.CompletedProcess(
            ["aginti", "resume"],
            0,
            stdout='{"ok":true,"sessionId":"web-agent-reused","result":"CHAT: second","failed":false}',
            stderr="",
        )
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "aginti_sessions"
            with (
                mock.patch.object(backend, "AGINTI_SESSION_DIR", session_dir),
                mock.patch.object(backend, "AGINTI_REGISTRY", session_dir / "sessions.local.json"),
                mock.patch.object(backend, "resolve_command_executable", return_value="aginti"),
                mock.patch.object(
                    backend,
                    "run_process_group",
                    side_effect=[first, second],
                ) as run,
            ):
                initial = backend.run_aginti_session(
                    "first prompt",
                    chat_name="EchoMind",
                    role="fast",
                    model="aginti",
                    reasoning_effort="low",
                    sandbox="read-only",
                    timeout_seconds=120,
                    workdir=ROOT,
                    backend_config={"wrap_prompt": False, "provider_chain": ["deepseek"]},
                )
                resumed = backend.run_aginti_session(
                    "follow-up prompt",
                    chat_name="EchoMind",
                    role="fast",
                    model="aginti",
                    reasoning_effort="low",
                    sandbox="read-only",
                    timeout_seconds=120,
                    workdir=ROOT,
                    backend_config={"wrap_prompt": False, "provider_chain": ["deepseek"]},
                )

            commands = [call.args[0] for call in run.call_args_list]
            self.assertEqual(commands[0][1], "run")
            self.assertIn("--session-id", commands[0])
            self.assertEqual(commands[1][1:3], ["resume", "web-agent-reused"])
            self.assertFalse(initial["resumed"])
            self.assertTrue(resumed["resumed"])
            registry = json.loads((session_dir / "sessions.local.json").read_text(encoding="utf-8"))
            record = next(iter(registry.values()))
            self.assertEqual(record["thread_id"], "web-agent-reused")
            self.assertEqual(record["turn_count"], 2)

    def test_aginti_resumed_turn_cannot_reenable_wrappers(self) -> None:
        backend = load_backend()
        command = backend.aginti_command(
            model="aginti", role="worker", sandbox="danger-full-access",
            session_id="saved-session", provider="deepseek",
            backend_config={
                "command": ["aginti", "--allow-wrappers"],
                "args": ["--no-wrappers", "--allow-wrappers"],
            },
        )
        self.assertEqual(command[1:3], ["resume", "saved-session"])
        self.assertEqual(command.count("--no-wrappers"), 1)
        self.assertNotIn("--allow-wrappers", command)

    def test_aginti_timeout_preserves_saved_work_and_resumes_next_turn(self) -> None:
        backend = load_backend()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry_dir = root / "registry"
            source = root / "input.txt"
            source.write_text("keep this input unchanged")

            def fake_process(command, **_kwargs):
                if command[1] == "run":
                    session_id = command[command.index("--session-id") + 1]
                    state_dir = root / "states" / session_id
                    state_dir.mkdir(parents=True)
                    (state_dir / "state.json").write_text(json.dumps({"sessionId": session_id}))
                    pointer = root / ".aginti-sessions" / session_id / "session.json"
                    pointer.parent.mkdir(parents=True)
                    pointer.write_text(json.dumps({
                        "sessionId": session_id, "commandCwd": str(root),
                        "sessionDir": str(state_dir),
                    }))
                    (root / "partial-report.txt").write_text("already created")
                    raise subprocess.TimeoutExpired(command, 30)
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
                    "ok": True, "sessionId": command[2], "result": "CHAT: finished",
                }), stderr="")

            with (
                mock.patch.object(backend, "AGINTI_SESSION_DIR", registry_dir),
                mock.patch.object(backend, "AGINTI_REGISTRY", registry_dir / "sessions.json"),
                mock.patch.object(backend, "resolve_command_executable", return_value="aginti"),
                mock.patch.object(backend, "run_process_group", side_effect=fake_process) as run,
            ):
                args = dict(
                    chat_name="test-chat", role="worker", model="aginti",
                    reasoning_effort="low", sandbox="danger-full-access",
                    timeout_seconds=30, workdir=root,
                    backend_config={"provider_chain": ["deepseek"]},
                )
                failed = backend.run_aginti_session("Create the report", **args)
                registry = json.loads((registry_dir / "sessions.json").read_text())
                resumed = backend.run_aginti_session("Continue without repeating completed work", **args)

            self.assertFalse(failed["ok"])
            self.assertEqual(failed["returncode"], 124)
            record = next(iter(registry.values()))
            self.assertEqual(record["thread_id"], failed["thread_id"])
            self.assertEqual(record["last_status"], "failed")
            self.assertEqual(run.call_args_list[1].args[0][1:3], ["resume", failed["thread_id"]])
            self.assertTrue(resumed["ok"])
            self.assertEqual(source.read_text(), "keep this input unchanged")
            self.assertEqual((root / "partial-report.txt").read_text(), "already created")

    def test_failed_aginti_without_durable_state_is_not_registered(self) -> None:
        backend = load_backend()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            registry_dir = root / "registry"
            with (
                mock.patch.object(backend, "AGINTI_SESSION_DIR", registry_dir),
                mock.patch.object(backend, "AGINTI_REGISTRY", registry_dir / "sessions.json"),
                mock.patch.object(backend, "resolve_command_executable", return_value="aginti"),
                mock.patch.object(backend, "run_process_group", side_effect=subprocess.TimeoutExpired("aginti", 1)),
            ):
                result = backend.run_aginti_session(
                    "Create a report", chat_name="test-chat", role="worker", model="aginti",
                    reasoning_effort="low", sandbox="danger-full-access",
                    timeout_seconds=1, workdir=root,
                    backend_config={"provider_chain": ["deepseek"]},
                )
            self.assertFalse(result["ok"])
            self.assertFalse((registry_dir / "sessions.json").exists())

    def test_aginti_durable_pointer_rejects_wrong_workspace_and_missing_state(self) -> None:
        backend = load_backend()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session_id = "test-session"
            state_dir = root / "states" / session_id
            state_dir.mkdir(parents=True)
            pointer = root / ".aginti-sessions" / session_id / "session.json"
            pointer.parent.mkdir(parents=True)
            payload = {"sessionId": session_id, "commandCwd": str(root), "sessionDir": str(state_dir)}
            pointer.write_text(json.dumps(payload))
            self.assertFalse(backend.aginti_durable_session_exists(session_id, workdir=root))
            (state_dir / "state.json").write_text(json.dumps({"sessionId": session_id}))
            self.assertTrue(backend.aginti_durable_session_exists(session_id, workdir=root))
            state = {"sessionId": session_id, "goal": "exact task",
                     "meta": {"goalContract": {"activeGoal": "exact task", "status": "paused"}}}
            (state_dir / "state.json").write_text(json.dumps(state))
            self.assertTrue(backend.aginti_durable_session_exists(session_id, workdir=root, expected_goal="exact task"))
            self.assertFalse(backend.aginti_durable_session_exists(session_id, workdir=root, expected_goal="other task"))
            state["meta"]["goalContract"]["status"] = "completed"
            (state_dir / "state.json").write_text(json.dumps(state))
            self.assertFalse(backend.aginti_durable_session_exists(session_id, workdir=root, expected_goal="exact task"))
            payload["commandCwd"] = str(root / "other-chat")
            pointer.write_text(json.dumps(payload))
            self.assertFalse(backend.aginti_durable_session_exists(session_id, workdir=root))
            self.assertFalse(backend.aginti_durable_session_exists("../other-chat", workdir=root))

    def test_backend_specific_prompt_replaces_oversized_codex_prompt_for_aginti(self) -> None:
        backend = load_backend()
        codex_prompts: list[str] = []
        aginti_prompts: list[str] = []

        def codex(prompt: str, **_kwargs: object) -> dict[str, object]:
            codex_prompts.append(prompt)
            return {
                "ok": False,
                "message": "quota exceeded",
                "returncode": 1,
                "stderr_tail": "quota exceeded",
            }

        def aginti(prompt: str, **_kwargs: object) -> dict[str, object]:
            aginti_prompts.append(prompt)
            return {
                "ok": True,
                "message": "CHAT: compact fallback worked",
                "returncode": 0,
                "thread_id": "",
            }

        with (
            mock.patch.object(backend, "run_codex_session", side_effect=codex),
            mock.patch.object(backend, "run_aginti_session", side_effect=aginti),
        ):
            result = backend.run_agent_session(
                "FULL " + ("global handbook " * 5000),
                backend="codex",
                chat_name="LabAgent",
                role="worker",
                model="gpt-5.6-sol",
                reasoning_effort="medium",
                sandbox="read-only",
                timeout_seconds=30,
                workdir=ROOT,
                backend_config={
                    "agent_fallbacks": {
                        "fallback_to_aginti": True,
                        "purchased_credit_retry": False,
                    }
                },
                backend_prompts={"aginti": "COMPACT exact routine packet"},
            )

        self.assertTrue(result["ok"])
        self.assertEqual(len(codex_prompts), 1)
        self.assertGreater(len(codex_prompts[0]), 50000)
        self.assertEqual(len(aginti_prompts), 1)
        self.assertTrue(aginti_prompts[0].endswith("COMPACT exact routine packet"))
        self.assertIn("Exact-chat workspace boundary", aginti_prompts[0])

    def test_aginti_retries_explicit_provider_only_for_pre_inference_failure(self) -> None:
        backend = load_backend()
        failed = subprocess.CompletedProcess(
            ["aginti", "run"],
            1,
            stdout='{"ok":false,"reason":"DeepSeek API key is not configured"}',
            stderr="",
        )
        succeeded = subprocess.CompletedProcess(
            ["aginti", "run"],
            0,
            stdout='{"ok":true,"sessionId":"test","result":"CHAT: local fallback worked","failed":false}',
            stderr="",
        )
        with (
            mock.patch.dict(
                os.environ,
                {
                    "WECHAT_AGINTI_PROVIDER_CHAIN": "",
                    "WECOM_AGINTI_PROVIDER_CHAIN": "",
                    "LABCANVAS_AGINTI_PROVIDER_CHAIN": "",
                    "LABCANVAS_AGINTI_LOCALLLM_COMPLETE_MARKER": "",
                },
                clear=False,
            ),
            mock.patch.object(backend, "resolve_command_executable", return_value="aginti"),
            mock.patch.object(
                backend,
                "run_process_group",
                side_effect=[failed, succeeded],
            ) as run,
        ):
            result = backend.run_aginti_session(
                "exact prompt",
                chat_name="LabAgent",
                role="worker",
                model="aginti",
                reasoning_effort="medium",
                sandbox="read-only",
                timeout_seconds=120,
                workdir=ROOT,
                reuse=False,
                backend_config={
                    "wrap_prompt": False,
                    "provider_chain": ["deepseek", "localllm"],
                    "provider_models": {"deepseek": "deepseek-v4-flash", "localllm": "localllm-fast"},
                },
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "localllm")
        self.assertEqual([item["provider"] for item in result["provider_attempts"]], ["deepseek", "localllm"])
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0][commands[0].index("--provider") + 1], "deepseek")
        self.assertEqual(commands[1][commands[1].index("--provider") + 1], "localllm")
        self.assertEqual(commands[0][commands[0].index("--model") + 1], "deepseek-v4-flash")
        self.assertEqual(commands[1][commands[1].index("--model") + 1], "localllm-fast")
        generated_session = commands[0][commands[0].index("--session-id") + 1]
        self.assertEqual(commands[1][1:3], ["resume", generated_session])
        prompts = [call.kwargs["input"] for call in run.call_args_list]
        self.assertEqual(prompts[0], "exact prompt")
        self.assertIn("verified pre-inference failure", prompts[1])
        self.assertIn("Exact current request", prompts[1])
        self.assertIn("exact prompt", prompts[1])
        self.assertEqual(
            result["provider_attempts"][0]["retry_mode"],
            "replay_current_request",
        )
        self.assertTrue(result["fallback_continued_same_session"])
        self.assertFalse(result["resumed"])

    def test_aginti_hands_off_http_402_balance_exhaustion_to_localllm(self) -> None:
        backend = load_backend()
        failed = subprocess.CompletedProcess(
            ["aginti", "run"],
            1,
            stdout="",
            stderr="402 Insufficient Balance",
        )
        succeeded = subprocess.CompletedProcess(
            ["aginti", "resume"],
            0,
            stdout='{"ok":true,"sessionId":"balance-session","result":"CHAT: local response","failed":false}',
            stderr="",
        )
        with (
            mock.patch.object(backend, "resolve_command_executable", return_value="aginti"),
            mock.patch.object(
                backend,
                "run_process_group",
                side_effect=[failed, succeeded],
            ) as run,
        ):
            result = backend.run_aginti_session(
                "exact prompt",
                chat_name="EchoMind",
                role="daily_language_pdf",
                model="aginti",
                reasoning_effort="high",
                sandbox="read-only",
                timeout_seconds=120,
                workdir=ROOT,
                reuse=False,
                backend_config={
                    "wrap_prompt": False,
                    "provider_chain": ["deepseek", "localllm"],
                    "provider_models": {
                        "deepseek": "deepseek-v4-flash",
                        "localllm": "localllm-deep",
                    },
                },
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "localllm")
        self.assertEqual(result["provider_attempts"][0]["failure_kind"], "quota")
        self.assertTrue(result["provider_attempts"][0]["retry_safe"])
        self.assertEqual(
            result["provider_attempts"][0]["retry_mode"],
            "replay_current_request",
        )
        self.assertEqual(run.call_count, 2)
        self.assertIn("Exact current request", run.call_args_list[1].kwargs["input"])
        self.assertIn("exact prompt", run.call_args_list[1].kwargs["input"])

    def test_aginti_hands_off_recoverable_runtime_stop_in_same_session(self) -> None:
        backend = load_backend()
        failed = subprocess.CompletedProcess(
            ["aginti", "run"],
            1,
            stdout=json.dumps(
                {
                    "ok": False,
                    "sessionId": "recoverable-session",
                    "result": "Stopped before dispatching an invalid batch.",
                    "stopped": True,
                    "failed": True,
                    "reason": "tool_contract_violation",
                }
            ),
            stderr="",
        )
        succeeded = subprocess.CompletedProcess(
            ["aginti", "resume"],
            0,
            stdout=json.dumps(
                {
                    "ok": True,
                    "sessionId": "recoverable-session",
                    "result": "CHAT: continued with the remaining safe work",
                    "failed": False,
                }
            ),
            stderr="",
        )
        with (
            mock.patch.object(backend, "resolve_command_executable", return_value="aginti"),
            mock.patch.object(backend, "run_process_group", side_effect=[failed, succeeded]) as run,
            mock.patch.object(backend, "aginti_durable_session_exists", return_value=True),
        ):
            result = backend.run_aginti_session(
                "exact prompt",
                chat_name="LabAgent",
                role="worker",
                model="aginti",
                reasoning_effort="medium",
                sandbox="danger-full-access",
                timeout_seconds=120,
                workdir=ROOT,
                reuse=False,
                backend_config={
                    "wrap_prompt": False,
                    "provider_chain": ["deepseek", "localllm"],
                },
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "localllm")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[1].args[0][1:3], ["resume", "recoverable-session"])
        self.assertEqual("Continue the current task.", run.call_args_list[1].kwargs["input"])
        self.assertNotIn("exact prompt", run.call_args_list[1].kwargs["input"])
        self.assertEqual(
            result["provider_attempts"][0]["retry_mode"],
            "resume_durable_state",
        )

    def test_handoff_still_validates_host_json_and_never_replays_an_unbound_turn(self):
        backend = load_backend()
        failed = subprocess.CompletedProcess([], 1, '{"ok":false,"reason":"empty_model_response"}', "")
        status_only = subprocess.CompletedProcess([], 0, '{"ok":true,"result":"CHAT: resumed"}', "")
        prompt = "Return one strict JSON object and no prose. Summarize both readings."
        for verified in (True, False):
            with (mock.patch.object(backend, "resolve_command_executable", return_value="aginti"),
                  mock.patch.object(backend, "aginti_durable_session_exists", return_value=verified),
                  mock.patch.object(backend, "run_process_group", side_effect=[failed, status_only]) as run):
                result = backend.run_aginti_provider_chain(
                    prompt, chat_name="group", role="worker", model="aginti", reasoning_effort="low",
                    sandbox="read-only", timeout_seconds=30, workdir=ROOT, previous_id="previous",
                    new_session_id="", backend_config={"provider_chain":["deepseek","localllm"]})
            self.assertFalse(result["ok"])
            self.assertEqual(run.call_count, 2 if verified else 1)
            if verified:
                self.assertEqual(result["message_source"], "strict_json_contract_rejected")
            else:
                self.assertTrue(result["checkpoint_unverified"])

    def test_tool_free_second_provider_gets_the_question_not_a_resume_receipt(self):
        backend = load_backend()
        prompt = "Return one strict JSON object and no prose. What is 7+5?"
        failed = subprocess.CompletedProcess([], 1, '{"ok":false,"reason":"empty_model_response"}', "")
        success = subprocess.CompletedProcess([], 0, json.dumps({"ok":True, "result":'{"message":"12"}'}), "")
        with (mock.patch.object(backend, "resolve_command_executable", return_value="aginti"),
              mock.patch.object(backend, "run_process_group", side_effect=[failed, success]) as run):
            result = backend.run_aginti_provider_chain(
                prompt, chat_name="group", role="chat-summary", model="aginti", reasoning_effort="low",
                sandbox="read-only", timeout_seconds=30, workdir=ROOT, previous_id="prior", new_session_id="",
                backend_config={"provider_chain":["deepseek","localllm"]})
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider_attempts"][0]["retry_mode"], "retry_text_only")
        self.assertIn(prompt, run.call_args_list[1].kwargs["input"])
        for option in ["--no-shell", "--no-file-tools", "--no-auxiliary-tools", "--no-mcp"]:
            self.assertIn(option, run.call_args_list[1].args[0])

    def test_response_only_aginti_role_retires_context_exhausted_session(self) -> None:
        backend = load_backend()
        exhausted = {
            "ok": False,
            "message": "",
            "thread_id": "old-session",
            "returncode": 1,
            "stderr_tail": "envelope exceeds the configured LocalLLM context window",
        }
        recovered = {
            "ok": True,
            "message": "fresh bounded response",
            "thread_id": "fresh-session",
            "returncode": 0,
        }
        with (
            mock.patch.object(backend, "read_aginti_session_id", return_value="old-session"),
            mock.patch.object(
                backend,
                "run_aginti_provider_chain",
                side_effect=[exhausted, recovered],
            ) as run,
            mock.patch.object(backend, "clear_aginti_session_id") as clear,
            mock.patch.object(backend, "persist_aginti_session") as persist,
        ):
            result = backend.run_aginti_session(
                "current bounded prompt",
                chat_name="career-daily-test",
                role="career_daily",
                model="gpt-5.6-sol",
                reasoning_effort="xhigh",
                sandbox="read-only",
                timeout_seconds=120,
                workdir=ROOT,
                reuse=True,
                backend_config={},
            )

        self.assertTrue(result["ok"])
        self.assertTrue(result["context_session_recovered"])
        self.assertTrue(result["fallback_started"])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].kwargs["previous_id"], "old-session")
        self.assertEqual(run.call_args_list[1].kwargs["previous_id"], "")
        self.assertTrue(run.call_args_list[1].kwargs["new_session_id"].startswith("web-agent-labcanvas-"))
        clear.assert_called_once_with(
            backend.session_key("career-daily-test", "career_daily"),
            expected_session_id="old-session",
        )
        persist.assert_called_once()

    def test_response_only_aginti_role_rotates_oversized_session_before_call(self) -> None:
        backend = load_backend()
        succeeded = {
            "ok": True,
            "message": "fresh response",
            "thread_id": "fresh-session",
            "returncode": 0,
        }
        with (
            mock.patch.object(backend, "read_aginti_session_id", return_value="old-session"),
            mock.patch.object(backend, "aginti_session_context_oversized", return_value=True),
            mock.patch.object(backend, "run_aginti_provider_chain", return_value=succeeded) as run,
            mock.patch.object(backend, "clear_aginti_session_id") as clear,
            mock.patch.object(backend, "persist_aginti_session"),
        ):
            result = backend.run_aginti_session(
                "current bounded prompt",
                chat_name="career-preflight-test",
                role="career_daily",
                model="gpt-5.6-sol",
                reasoning_effort="xhigh",
                sandbox="read-only",
                timeout_seconds=120,
                workdir=ROOT,
                reuse=True,
                backend_config={},
            )

        self.assertTrue(result["ok"])
        self.assertTrue(result["context_session_rotated"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs["previous_id"], "")
        self.assertTrue(run.call_args.kwargs["new_session_id"].startswith("web-agent-labcanvas-"))
        clear.assert_called_once_with(
            backend.session_key("career-preflight-test", "career_daily"),
            expected_session_id="old-session",
        )

    def test_aginti_session_health_rotates_repeatedly_compacted_state(self) -> None:
        backend = load_backend()
        with tempfile.TemporaryDirectory() as tmp:
            session_id = "compaction-poisoned-session"
            state_dir = Path(tmp) / session_id
            state_dir.mkdir()
            (state_dir / "state.json").write_text(
                json.dumps(
                    {
                        "messages": [{"content": "small reusable context"}],
                        "meta": {
                            "contextBudget": {"compactions": 25},
                            "toolLoop": {"stagnationEpoch": 4},
                        },
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(
                backend,
                "aginti_session_dirs",
                return_value=[Path(tmp)],
            ):
                rotate = backend.aginti_session_context_oversized(
                    session_id,
                    {"response_session_max_chars": 400000},
                )
        self.assertTrue(rotate)

    def test_aginti_session_health_keeps_bounded_productive_state(self) -> None:
        backend = load_backend()
        with tempfile.TemporaryDirectory() as tmp:
            session_id = "productive-session"
            state_dir = Path(tmp) / session_id
            state_dir.mkdir()
            (state_dir / "state.json").write_text(
                json.dumps(
                    {
                        "messages": [{"content": "useful context" * 100}],
                        "meta": {
                            "contextBudget": {"compactions": 2},
                            "toolLoop": {"stagnationEpoch": 12},
                        },
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(
                backend,
                "aginti_session_dirs",
                return_value=[Path(tmp)],
            ):
                rotate = backend.aginti_session_context_oversized(
                    session_id,
                    {"response_session_max_chars": 400000},
                )
        self.assertFalse(rotate)

    def test_tool_capable_aginti_role_recovers_pre_inference_context_failure(self) -> None:
        backend = load_backend()
        exhausted = {
            "ok": False,
            "message": "",
            "thread_id": "old-session",
            "returncode": 1,
            "stderr_tail": "maximum context length exceeded",
        }
        recovered = {
            "ok": True,
            "message": "fresh bounded worker response",
            "thread_id": "fresh-session",
            "returncode": 0,
        }
        with (
            mock.patch.object(backend, "read_aginti_session_id", return_value="old-session"),
            mock.patch.object(
                backend,
                "run_aginti_provider_chain",
                side_effect=[exhausted, recovered],
            ) as run,
            mock.patch.object(backend, "clear_aginti_session_id") as clear,
            mock.patch.object(backend, "persist_aginti_session"),
        ):
            result = backend.run_aginti_session(
                "tool-capable task",
                chat_name="LabAgent",
                role="worker",
                model="gpt-5.6-sol",
                reasoning_effort="medium",
                sandbox="danger-full-access",
                timeout_seconds=120,
                workdir=ROOT,
                reuse=True,
                backend_config={},
            )

        self.assertTrue(result["ok"])
        self.assertTrue(result["context_session_recovered"])
        self.assertTrue(result["fallback_started"])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].kwargs["previous_id"], "old-session")
        self.assertEqual(run.call_args_list[1].kwargs["previous_id"], "")
        clear.assert_called_once_with(
            backend.session_key("LabAgent", "worker"),
            expected_session_id="old-session",
        )

    def test_aginti_shared_backend_reads_wecom_provider_environment(self) -> None:
        backend = load_backend()

        with mock.patch.dict(
            os.environ,
            {
                "WECOM_AGINTI_PROVIDER_CHAIN": "localllm,deepseek",
                "WECOM_AGINTI_WORKSPACE": str(ROOT),
            },
            clear=True,
        ):
            providers = backend.aginti_provider_chain({})
            workdir = backend.aginti_workdir_from_config({}, ROOT.parent)

        self.assertEqual(providers, ["localllm", "deepseek"])
        self.assertEqual(workdir, ROOT)

    def test_aginti_provider_environment_overrides_task_default_chain(self) -> None:
        backend = load_backend()

        with mock.patch.dict(
            os.environ,
            {"WECHAT_AGINTI_PROVIDER_CHAIN": "deepseek"},
            clear=True,
        ):
            providers = backend.aginti_provider_chain(
                {"provider_chain": ["deepseek", "localllm"]}
            )

        self.assertEqual(providers, ["deepseek"])

    def test_aginti_environment_skips_empty_transport_alias(self) -> None:
        backend = load_backend()

        with mock.patch.dict(
            os.environ,
            {
                "WECHAT_AGINTI_PROVIDER_CHAIN": "",
                "WECOM_AGINTI_PROVIDER_CHAIN": "deepseek",
            },
            clear=True,
        ):
            providers = backend.aginti_provider_chain({})

        self.assertEqual(providers, ["deepseek"])

    def test_aginti_missing_maintenance_marker_fences_localllm(self) -> None:
        backend = load_backend()

        with tempfile.TemporaryDirectory() as tmpdir:
            marker = Path(tmpdir) / "COMPLETE.json"
            with mock.patch.dict(
                os.environ,
                {
                    "WECOM_AGINTI_PROVIDER_CHAIN": "localllm,deepseek",
                    "LABCANVAS_AGINTI_LOCALLLM_COMPLETE_MARKER": str(marker),
                },
                clear=True,
            ):
                providers = backend.aginti_provider_chain({})

        self.assertEqual(providers, ["deepseek"])

    def test_aginti_completed_maintenance_marker_restores_localllm(self) -> None:
        backend = load_backend()

        with tempfile.TemporaryDirectory() as tmpdir:
            marker = Path(tmpdir) / "COMPLETE.json"
            marker.write_text("{}\n", encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {
                    "WECOM_AGINTI_PROVIDER_CHAIN": "localllm,deepseek",
                    "LABCANVAS_AGINTI_LOCALLLM_COMPLETE_MARKER": str(marker),
                },
                clear=True,
            ):
                providers = backend.aginti_provider_chain({})

        self.assertEqual(providers, ["localllm", "deepseek"])

    def test_aginti_only_fenced_provider_keeps_online_route(self) -> None:
        backend = load_backend()

        with tempfile.TemporaryDirectory() as tmpdir:
            marker = Path(tmpdir) / "COMPLETE.json"
            with mock.patch.dict(
                os.environ,
                {
                    "WECHAT_AGINTI_PROVIDER_CHAIN": "localllm",
                    "LABCANVAS_AGINTI_LOCALLLM_COMPLETE_MARKER": str(marker),
                },
                clear=True,
            ):
                providers = backend.aginti_provider_chain({})

        self.assertEqual(providers, ["deepseek"])

    def test_aginti_does_not_replay_unknown_task_failure_on_another_provider(self) -> None:
        backend = load_backend()
        failed = subprocess.CompletedProcess(
            ["aginti", "run"],
            1,
            stdout='{"ok":false,"reason":"artifact validation failed after execution"}',
            stderr="",
        )
        with (
            mock.patch.object(backend, "resolve_command_executable", return_value="aginti"),
            mock.patch.object(backend, "run_process_group", return_value=failed) as run,
        ):
            result = backend.run_aginti_session(
                "exact prompt",
                chat_name="LabAgent",
                role="worker",
                model="aginti",
                reasoning_effort="medium",
                sandbox="read-only",
                timeout_seconds=120,
                workdir=ROOT,
                reuse=False,
                backend_config={
                    "wrap_prompt": False,
                    "provider_chain": ["deepseek", "localllm"],
                },
            )

        self.assertFalse(result["ok"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(result["provider"], "deepseek")

    def test_aginti_resolves_from_nvm_when_service_path_is_minimal(self) -> None:
        backend = load_backend()
        with tempfile.TemporaryDirectory() as tmp:
            executable = Path(tmp) / ".nvm" / "versions" / "node" / "v22.0.0" / "bin" / "aginti"
            executable.parent.mkdir(parents=True)
            executable.write_text("#!/bin/sh\n", encoding="utf-8")
            executable.chmod(0o755)
            with mock.patch.object(backend.shutil, "which", return_value=None), mock.patch.object(
                backend.Path, "home", return_value=Path(tmp)
            ):
                resolved = backend.resolve_command_executable("aginti")

        self.assertEqual(resolved, str(executable.resolve()))

    def test_backend_available_checks_aginti_not_codex(self) -> None:
        backend = load_backend()
        with mock.patch.object(backend, "resolve_command_executable", return_value="/opt/aginti") as resolve:
            available = backend.backend_available("aginti")

        self.assertEqual(available, "/opt/aginti")
        resolve.assert_called_once_with("aginti")

    def test_aginti_service_uses_node_from_resolved_npm_installation(self) -> None:
        backend = load_backend()
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "node-v22"
            node = prefix / "bin" / "node"
            node.parent.mkdir(parents=True)
            node.write_text("#!/bin/sh\n", encoding="utf-8")
            node.chmod(0o755)
            cli = prefix / "lib/node_modules/example/bin/aginti-cli.js"
            cli.parent.mkdir(parents=True)
            cli.write_text("#!/usr/bin/env node\n", encoding="utf-8")
            cli.chmod(0o755)
            link = prefix / "bin/aginti"
            link.symlink_to(cli)
            for executable in (link, cli):
                with self.subTest(executable=executable), mock.patch.dict(
                    backend.os.environ, {"PATH": f"/usr/bin:{node.parent}"}
                ):
                    env = backend.aginti_subprocess_env(str(executable))
                    self.assertEqual(env["PATH"].split(":")[0], str(node.parent))
                    self.assertEqual(env["PATH"].split(":").count(str(node.parent)), 1)
                    self.assertEqual(backend.os.environ["PATH"], f"/usr/bin:{node.parent}")

    def test_aginti_runtime_error_does_not_retry_another_provider(self) -> None:
        backend = load_backend()
        result = {
            "ok": False, "returncode": 1, "thread_id": "unused-session",
            "message_source": "invalid_machine_json",
            "stderr_tail": "You are running Node.js 18.19.1. Playwright requires Node.js 20 or higher.",
        }
        self.assertEqual(backend.aginti_provider_retry_mode(result), "")

    def test_aginti_custom_non_node_wrapper_keeps_its_environment(self) -> None:
        backend = load_backend()
        with tempfile.TemporaryDirectory() as tmp:
            wrapper = Path(tmp) / "agent-wrapper"
            wrapper.write_text("#!/bin/sh\nexec custom-agent\n")
            with mock.patch.dict(backend.os.environ, {"PATH": "/custom/bin:/usr/bin"}):
                self.assertEqual(backend.aginti_subprocess_env(str(wrapper))["PATH"],
                                 "/custom/bin:/usr/bin")

    def test_codex_model_entitlement_error_is_not_empty_or_quota(self) -> None:
        backend = load_backend()
        result = {"ok": False, "returncode": 1, "message": "", "stdout_tail":
                  '{"type":"turn.failed","error":{"code":"model_not_found","message":'
                  '"The selected model is not supported when using Codex with a ChatGPT account."}}'}
        self.assertEqual(backend.classify_backend_failure(result), "model_unavailable")

    def test_aginti_message_comes_from_final_session_assistant_turn(self) -> None:
        backend = load_backend()
        session_id = "web-agent-11111111-2222-3333-4444-555555555555"
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / session_id
            state_dir.mkdir(parents=True)
            (state_dir / "state.json").write_text(
                '{"messages":['
                '{"role":"user","content":"Goal: exact current prompt"},'
                '{"role":"assistant","content":"CHAT: actual language answer"}'
                ']}',
                encoding="utf-8",
            )
            message, source = backend.extract_aginti_user_message(
                f"Session: {session_id}\nProvider: test\nPlan:\n1. internal plan\n",
                backend_config={
                    "sessions_dir": tmp,
                    "machine_mode": False,
                    "allow_legacy_output": True,
                },
                expected_prompt="exact current prompt",
            )

        self.assertEqual(message, "CHAT: actual language answer")
        self.assertEqual(source, "session_state")

    def test_aginti_session_state_must_belong_to_the_current_prompt(self) -> None:
        backend = load_backend()
        session_id = "web-agent-11111111-2222-3333-4444-555555555555"
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / session_id
            state_dir.mkdir(parents=True)
            (state_dir / "state.json").write_text(
                '{"messages":['
                '{"role":"user","content":"Goal: unrelated old task"},'
                '{"role":"assistant","content":"CHAT: stale answer"}'
                ']}',
                encoding="utf-8",
            )
            message, source = backend.extract_aginti_user_message(
                f"Session: {session_id}\nProvider: test\n",
                backend_config={
                    "sessions_dir": tmp,
                    "machine_mode": False,
                    "allow_legacy_output": True,
                },
                expected_prompt="exact current prompt",
            )

        self.assertEqual(message, "")
        self.assertEqual(source, "unavailable")

    def test_aginti_machine_mode_rejects_console_pollution(self) -> None:
        backend = load_backend()

        message, source = backend.extract_aginti_user_message(
            'Session: old\n{"ok":true,"result":"CHAT: answer"}',
            backend_config={},
        )

        self.assertEqual(message, "")
        self.assertEqual(source, "invalid_machine_json")

    def test_aginti_contract_rejects_internal_runtime_report(self) -> None:
        backend = load_backend()

        reason = backend.aginti_result_contract_error(
            "## SCS Hard Contract\nValidator report: unrelated output",
            expected_prompt="Answer the current question.",
        )

        self.assertEqual(reason, "internal_runtime_report_rejected")

        tool_reason = backend.aginti_result_contract_error(
            "CHAT: answer\nTool: web_search\nOutput: internal trace",
            expected_prompt="Answer the current question.",
        )
        self.assertEqual(tool_reason, "internal_tool_output_rejected")

    def test_aginti_contract_rejects_unexecuted_dsml_tool_envelope(self) -> None:
        backend = load_backend()

        reason = backend.aginti_result_contract_error(
            (
                '<｜｜DSML｜｜tool_calls>\n'
                '<｜｜DSML｜｜invoke name="read_file">\n'
                '<｜｜DSML｜｜parameter name="file">README.md'
                '</｜｜DSML｜｜parameter>\n'
                '</｜｜DSML｜｜invoke>\n'
                '</｜｜DSML｜｜tool_calls>'
            ),
            expected_prompt="Read the project and answer the current question.",
        )

        self.assertEqual(reason, "unresolved_tool_protocol")

    def test_aginti_strict_json_contract_normalizes_fenced_object(self) -> None:
        backend = load_backend()
        prompt = "Return one strict JSON object and no prose."
        message = (
            "The requested artifact is ready.\n\n"
            "```json\n"
            '{"message":"完成","files":["output/report.pdf"]}'
            "\n```"
        )

        normalized = backend.normalize_aginti_strict_json_message(
            message,
            expected_prompt=prompt,
        )

        self.assertEqual(
            json.loads(normalized),
            {"message": "完成", "files": ["output/report.pdf"]},
        )
        self.assertEqual(
            backend.aginti_result_contract_error(
                normalized,
                expected_prompt=prompt,
            ),
            "",
        )

    def test_aginti_strict_json_contract_still_rejects_plain_prose(self) -> None:
        backend = load_backend()

        reason = backend.aginti_result_contract_error(
            "The artifact is ready but no structured result was returned.",
            expected_prompt="Return one strict JSON object and no prose.",
        )

        self.assertEqual(reason, "strict_json_contract_rejected")

    def test_global_policy_vetoes_local_purchased_credit_retry(self) -> None:
        backend = load_backend()
        calls: list[dict[str, object]] = []
        original = backend.run_codex_session
        try:
            def fake_run_codex_session(prompt: str, **kwargs: object) -> dict[str, object]:
                calls.append({"prompt": prompt, **kwargs})
                if len(calls) == 1:
                    return {
                        "ok": False,
                        "message": "quota exceeded",
                        "thread_id": "",
                        "returncode": 1,
                        "stderr_tail": "quota exceeded",
                    }
                return {
                    "ok": True,
                    "message": "CHAT: paid-credit retry worked",
                    "thread_id": "paid-credit",
                    "returncode": 0,
                }

            backend.run_codex_session = fake_run_codex_session
            with mock.patch.object(backend, "purchased_codex_credits_available", return_value=True):
                result = backend.run_agent_session(
                    "hello",
                    backend="codex",
                    chat_name="LabAgent",
                    role="worker",
                    model="gpt-5.6-sol",
                    reasoning_effort="medium",
                    sandbox="read-only",
                    timeout_seconds=30,
                    workdir=ROOT,
                    backend_config={
                        "agent_fallbacks": {
                            "fallback_to_aginti": False,
                            "purchased_credit_retry": True,
                        }
                    },
                )
        finally:
            backend.run_codex_session = original

        self.assertFalse(result["ok"])
        self.assertEqual(len(calls), 1)
        self.assertFalse(any(attempt.get("credit_retry") for attempt in result["backend_attempts"]))

    def test_metadata_only_aginti_fallback_is_rejected(self) -> None:
        backend = load_backend()
        original_codex = backend.run_codex_session
        original_aginti = backend.run_aginti_session
        try:
            backend.run_codex_session = lambda *args, **kwargs: {
                "ok": False,
                "message": "Codex failed: timed out before completing the turn.",
                "thread_id": "",
                "returncode": 124,
                "stderr_tail": "timeout",
            }
            backend.run_aginti_session = lambda *args, **kwargs: {
                "ok": True,
                "message": "Session: web-agent-4a6d272a-b13d-4a16-ab2e-5fcdececdd12",
                "thread_id": "",
                "returncode": 0,
            }
            result = backend.run_agent_session(
                "hello",
                backend="codex",
                chat_name="EchoMind",
                role="fast",
                model="gpt-5.6-sol",
                reasoning_effort="low",
                sandbox="read-only",
                timeout_seconds=25,
                workdir=ROOT,
                backend_config={
                    "agent_fallbacks": {
                        "fallback_to_aginti": True,
                        "fallback_on_timeout": True,
                    }
                },
            )
        finally:
            backend.run_codex_session = original_codex
            backend.run_aginti_session = original_aginti

        self.assertFalse(result["ok"])
        self.assertEqual(result["message"], "")
        self.assertEqual(result["reason"], "empty_response")
        self.assertTrue(result["backend_fallback_used"])

    def test_timeout_fallback_can_be_disabled(self) -> None:
        backend = load_backend()
        calls: list[dict[str, object]] = []
        original = backend.run_codex_session
        try:
            def fake_run_codex_session(prompt: str, **kwargs: object) -> dict[str, object]:
                calls.append({"prompt": prompt, **kwargs})
                return {
                    "ok": False,
                    "message": "Codex failed: timed out before completing the turn.",
                    "thread_id": "",
                    "returncode": 124,
                    "stderr_tail": "timeout",
                }

            backend.run_codex_session = fake_run_codex_session
            result = backend.run_agent_session(
                "hello",
                backend="codex",
                chat_name="EchoMind",
                role="fast",
                model="gpt-5.3-codex-spark",
                reasoning_effort="high",
                sandbox="read-only",
                timeout_seconds=30,
                workdir=ROOT,
                backend_config={"agent_fallbacks": {"fallback_to_aginti": True, "fallback_on_timeout": False}},
            )
        finally:
            backend.run_codex_session = original

        self.assertFalse(result["ok"])
        self.assertEqual(len(calls), 1)
        self.assertFalse(result["backend_fallback_used"])
        self.assertEqual(result["backend_attempts"][0]["failure_kind"], "timeout")

    def test_fallback_reads_top_level_aginti_config(self) -> None:
        backend = load_backend()
        aginti_calls: list[dict[str, object]] = []
        original_codex = backend.run_codex_session
        original_aginti = backend.run_aginti_session
        try:
            def fake_run_codex_session(prompt: str, **kwargs: object) -> dict[str, object]:
                return {
                    "ok": False,
                    "message": "Codex failed: timed out before completing the turn.",
                    "thread_id": "",
                    "returncode": 124,
                    "stderr_tail": "timeout",
                }

            def fake_run_aginti_session(prompt: str, **kwargs: object) -> dict[str, object]:
                aginti_calls.append({"prompt": prompt, **kwargs})
                return {"ok": True, "message": "CHAT: top-level aginti config", "thread_id": "", "returncode": 0}

            backend.run_codex_session = fake_run_codex_session
            backend.run_aginti_session = fake_run_aginti_session
            result = backend.run_agent_session(
                "hello",
                backend="codex",
                chat_name="懒人科研",
                role="worker",
                model="gpt-5.5",
                reasoning_effort="medium",
                sandbox="read-only",
                timeout_seconds=30,
                workdir=ROOT,
                backend_config={
                    "aginti": {"model": "aginti-fast", "reasoning_effort": "low", "timeout_seconds": 88},
                    "agent_fallbacks": {
                        "fallback_to_aginti": True,
                        "fallback_on_timeout": True,
                    },
                },
            )
        finally:
            backend.run_codex_session = original_codex
            backend.run_aginti_session = original_aginti

        self.assertTrue(result["ok"])
        self.assertEqual(result["backend"], "aginti")
        self.assertEqual(result["message"], "CHAT: top-level aginti config")
        self.assertEqual(result["model"], "aginti-fast")
        self.assertEqual(aginti_calls[0]["timeout_seconds"], 88)

    def test_claude_backend_uses_stdin_and_readonly_tool_block(self) -> None:
        backend = load_backend()
        original_run = backend.run_process_group
        original_registry = backend.CLAUDE_REGISTRY
        original_session_dir = backend.CLAUDE_SESSION_DIR
        calls: list[dict[str, object]] = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                backend.CLAUDE_SESSION_DIR = Path(tmp)
                backend.CLAUDE_REGISTRY = Path(tmp) / "sessions.local.json"

                def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                    calls.append({"command": command, **kwargs})
                    return subprocess.CompletedProcess(command, 0, "CHAT: ok\n", "")

                backend.run_process_group = fake_run
                result = backend.run_agent_session(
                    "long prompt body",
                    backend="claude",
                    chat_name="EchoMind",
                    role="fast",
                    model="gpt-5.5",
                    reasoning_effort="low",
                    sandbox="read-only",
                    timeout_seconds=30,
                    workdir=ROOT,
                    backend_config={"bin": "claude", "permission_mode": "bypassPermissions", "timeout_seconds": 77},
                )
        finally:
            backend.run_process_group = original_run
            backend.CLAUDE_REGISTRY = original_registry
            backend.CLAUDE_SESSION_DIR = original_session_dir

        command = calls[0]["command"]
        self.assertTrue(result["ok"])
        self.assertEqual(result["backend"], "claude")
        self.assertTrue(calls[0]["input"].endswith("long prompt body"))
        self.assertIn("Exact-chat workspace boundary", calls[0]["input"])
        self.assertEqual(calls[0]["timeout"], 77)
        self.assertIn("--session-id", command)
        self.assertIn("--disallowedTools", command)
        self.assertNotIn("gpt-5.5", command)


if __name__ == "__main__":
    unittest.main()
