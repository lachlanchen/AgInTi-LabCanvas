from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (
    ROOT
    / "agentic_tools"
    / "wechat_gui_agent"
    / "scripts"
    / "wechat_transport_stall_guard.py"
)
SPEC = importlib.util.spec_from_file_location("wechat_transport_stall_guard", SCRIPT)
assert SPEC and SPEC.loader
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


def schedule_state_reader(
    *,
    echo_last_loop_at: str,
    career_last_loop_at: str = "2026-07-22T11:59:30+00:00",
    career_overdue: bool = False,
    organizer_overdue: bool = False,
    career_next_attempt_at: str = "",
    organizer_next_attempt_at: str = "",
    echomind_pending_daily_pdf: bool = False,
    echomind_pending_daily_pdf_generated_at: str = "",
    echomind_last_daily_pdf_attempt_at: str = "",
    echomind_last_daily_pdf_attempt_date: str = "",
    echomind_last_daily_pdf_date: str = "",
    echomind_last_daily_pdf_error: str = "",
    echomind_pending_lesson: bool = False,
    echomind_pending_lesson_generated_at: str = "",
    echomind_phase: str = "waiting",
    echomind_pending_lesson_next_attempt_at: str = "",
    career_phase: str = "complete",
):
    def read(path: Path):
        if path == guard.ECHOMIND_SCHEDULE_STATE:
            state = {
                "interval_seconds": guard.ECHOMIND_INTERVAL_SECONDS,
                "last_loop_at": echo_last_loop_at,
                "scheduler_phase": echomind_phase,
            }
            if echomind_pending_daily_pdf:
                state["pending_daily_pdf"] = {
                    "date": "2026-07-21",
                    "pdf": "/private/review.pdf",
                }
                if echomind_pending_daily_pdf_generated_at:
                    state["pending_daily_pdf"]["generated_at"] = (
                        echomind_pending_daily_pdf_generated_at
                    )
                if echomind_last_daily_pdf_attempt_at:
                    state["last_daily_pdf_attempt_date"] = "2026-07-21"
                    state["last_daily_pdf_attempt_at"] = (
                        echomind_last_daily_pdf_attempt_at
                    )
            if echomind_last_daily_pdf_attempt_date:
                state["last_daily_pdf_attempt_date"] = (
                    echomind_last_daily_pdf_attempt_date
                )
            if echomind_last_daily_pdf_attempt_at:
                state["last_daily_pdf_attempt_at"] = (
                    echomind_last_daily_pdf_attempt_at
                )
            if echomind_last_daily_pdf_date:
                state["last_daily_pdf_date"] = echomind_last_daily_pdf_date
            if echomind_last_daily_pdf_error:
                state["last_daily_pdf_error"] = echomind_last_daily_pdf_error
            if echomind_pending_lesson:
                state["pending_lesson"] = {"message": "private lesson"}
                if echomind_pending_lesson_generated_at:
                    state["pending_lesson"]["generated_at"] = (
                        echomind_pending_lesson_generated_at
                    )
                if echomind_pending_lesson_next_attempt_at:
                    state["pending_lesson"]["next_attempt_at"] = (
                        echomind_pending_lesson_next_attempt_at
                    )
            return state
        if path == guard.WECHAT_CAREER_SCHEDULE_STATE:
            return {
                "last_loop_at": career_last_loop_at,
                "phase": career_phase,
                "date": "2026-07-22",
                "morning_time": "08:30",
                "career_complete": not career_overdue,
                "career_overdue": career_overdue,
                "organizer_required": True,
                "organizer_complete": not organizer_overdue,
                "organizer_overdue": organizer_overdue,
                "career_next_attempt_at": career_next_attempt_at,
                "organizer_next_attempt_at": organizer_next_attempt_at,
            }
        if path == guard.LABAGENT_SCHEDULE_HEARTBEAT:
            return {"checked_at": "2026-07-22T11:59:30+00:00", "ok": True}
        return json.loads(path.read_text(encoding="utf-8"))

    return read


class WeChatTransportStallGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        patcher = mock.patch.object(guard, "ECHOMIND_SCHEDULE_DISABLED", Path(temporary.name) / "disabled")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_disabled_echomind_is_not_stalled_or_repaired(self) -> None:
        guard.ECHOMIND_SCHEDULE_DISABLED.touch()
        with (
            mock.patch.object(Path, "read_text", side_effect=AssertionError("unexpected runtime file read")),
            mock.patch.object(guard, "tmux_session_live", return_value=False),
            mock.patch.object(guard, "read_json", side_effect=schedule_state_reader(
                echo_last_loop_at="2026-07-22T00:00:00+00:00",
                echomind_pending_daily_pdf=True,
                echomind_pending_lesson=True,
            )),
        ):
            status = guard.schedule_health(now=datetime(2026, 7, 22, 12, tzinfo=timezone.utc))
        echo = status["echomind"]
        self.assertFalse(echo["enabled"])
        self.assertFalse(echo["running"])
        self.assertTrue(echo["ok"])
        self.assertEqual(echo["phase"], "disabled")
        self.assertFalse(echo["pending_delivery"])
        with mock.patch.object(guard, "run_repair") as repair:
            guard.perform_repairs(
                {"issues": [{"code": "schedule_echomind_missing", "severity": "degraded"}]},
                {}, consecutive_failures=10, cooldown_seconds=0, max_sender_seconds=180,
            )
        repair.assert_not_called()

    def test_source_refresh_failure_and_staleness_are_not_healthy(self) -> None:
        now = datetime(2026, 9, 5, 7, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "refresh.json"
            self.assertFalse(guard.decrypt_refresh_health(path, now=now)["ok"])
            for ok, seconds, expected in ((True, 10, True), (False, 10, False), (True, 200, False), (True, -200, False), ("false", 10, False)):
                path.write_text(json.dumps({
                    "ok": ok, "checked_at": (now - timedelta(seconds=seconds)).isoformat(),
                    "status": "ready" if ok else "decrypt_failed", "failed_count": 0 if ok else 15,
                }))
                result = guard.decrypt_refresh_health(path, now=now)
                self.assertEqual(result["ok"], expected)
                self.assertEqual(result["age_seconds"], seconds)

            for state in ([], None, {"checked_at": now.isoformat(), "failed_count": "bad"}):
                path.write_text(json.dumps(state))
                self.assertFalse(guard.decrypt_refresh_health(path, now=now)["ok"])

    def test_source_refresh_uses_active_tiny11_store(self) -> None:
        tiny11 = {
            "ok": True,
            "state_age_seconds": 3,
            "binding_missing_chats": [],
        }
        with (
            mock.patch("wechat_transport_selection.tiny11_enabled", return_value=True),
            mock.patch("wechat_transport_selection.tiny11_health", return_value=tiny11),
            mock.patch.object(guard, "decrypt_refresh_health") as decrypt_health,
        ):
            result = guard.source_refresh_health()

        self.assertTrue(result["ok"])
        self.assertEqual(result["transport"], "wechat_tiny11")
        self.assertEqual(result["age_seconds"], 3)
        decrypt_health.assert_not_called()

    def test_source_refresh_distinguishes_login_from_stale_store(self) -> None:
        for client_status, expected in (
            ("entry_required", "login_required"),
            ("transport_unavailable", "refresh_stale"),
        ):
            with (
                self.subTest(client_status=client_status),
                mock.patch("wechat_transport_selection.tiny11_enabled", return_value=True),
                mock.patch("wechat_transport_selection.tiny11_health", return_value={
                    "ok": False, "status": client_status, "state_age_seconds": 2,
                }),
            ):
                result = guard.source_refresh_health()
            self.assertFalse(result["ok"])
            self.assertEqual(result["status"], expected)

    def test_agent_backend_runtime_status_exposes_emergency_override(self) -> None:
        with mock.patch.dict(
            "os.environ",
            {
                "WECOM_AGENT_BACKEND": "aginti",
                "WECHAT_AGENT_BACKEND": "aginti",
                "WECHAT_AGENT_FORCE_BACKEND": "codex",
                "WECHAT_AGENT_FORCE_DISABLE_AGINTI": "1",
            },
            clear=False,
        ):
            status = guard.agent_backend_runtime_status()

        self.assertTrue(status["ok"])
        self.assertEqual(status["requested_backend"], "aginti")
        self.assertEqual(status["effective_backend"], "codex")
        self.assertTrue(status["override_active"])
        self.assertTrue(status["aginti_disabled"])
        self.assertEqual(
            status["transports"]["wechat"]["effective_backend"],
            "codex",
        )
        self.assertEqual(
            status["transports"]["wecom"]["effective_backend"],
            "codex",
        )

    def test_health_alert_can_target_private_personal_wechat_device_inbox(self) -> None:
        completed = subprocess.CompletedProcess(
            ["wechat_gui_send.py"],
            0,
            json.dumps({"results": [{"target": "🍓My devices", "sent": True}]}),
            "",
        )
        with mock.patch.object(guard, "run_command", return_value=completed) as runner:
            result = guard.send_health_alert(
                transport="wechat",
                chat="🍓My devices",
                message="health degraded",
                task_id="health-1",
            )

        self.assertTrue(result["ok"])
        command = runner.call_args.args[0]
        self.assertIn(str(guard.WECHAT_GUI_SEND), command)
        self.assertEqual(command[command.index("--target") + 1], "🍓My devices")
        self.assertIn("--no-search", command)
        self.assertNotIn("LabAgent", command)

    def test_personal_wechat_outbox_recovery_runs_once_on_ready_transition(self) -> None:
        state: dict[str, object] = {"personal_wechat_transport_ready": False}
        unavailable = {
            "wechat_client": {"available": False},
            "android": {"endpoint_reachable": False, "device_authorized": False},
        }
        ready = {
            "wechat_client": {"available": False},
            "android": {"endpoint_reachable": True, "device_authorized": True},
        }

        with mock.patch.object(guard, "run_repair") as repair:
            self.assertIsNone(
                guard.recover_personal_wechat_outbox_after_reconnect(
                    unavailable,
                    state,
                )
            )
            repair.return_value = {"label": "wechat_outbox_reconnect", "ok": True}
            recovered = guard.recover_personal_wechat_outbox_after_reconnect(
                ready,
                state,
            )
            repeated = guard.recover_personal_wechat_outbox_after_reconnect(
                ready,
                state,
            )

        self.assertEqual(recovered, {"label": "wechat_outbox_reconnect", "ok": True})
        self.assertIsNone(repeated)
        self.assertTrue(state["personal_wechat_transport_ready"])
        self.assertIn("last_personal_wechat_outbox_recovery_at", state)
        repair.assert_called_once()
        command = repair.call_args.args[1]
        self.assertIn("--recover-expired-transport", command)
        self.assertEqual(
            command[command.index("--recover-expired-transport") + 1],
            "wechat",
        )
        self.assertEqual(command[command.index("--recovery-limit") + 1], "1")

    def test_failed_personal_wechat_outbox_recovery_retries_next_cycle(self) -> None:
        state: dict[str, object] = {"personal_wechat_transport_ready": False}
        ready = {
            "wechat_client": {"available": True},
            "android": {"endpoint_reachable": False, "device_authorized": False},
        }
        failed = {"label": "wechat_outbox_reconnect", "ok": False}
        succeeded = {"label": "wechat_outbox_reconnect", "ok": True}

        with mock.patch.object(
            guard,
            "run_repair",
            side_effect=[failed, succeeded],
        ) as repair:
            first = guard.recover_personal_wechat_outbox_after_reconnect(
                ready,
                state,
            )
            second = guard.recover_personal_wechat_outbox_after_reconnect(
                ready,
                state,
            )

        self.assertEqual(first, failed)
        self.assertEqual(second, succeeded)
        self.assertEqual(repair.call_count, 2)
        self.assertTrue(state["personal_wechat_transport_ready"])

    def test_virtual_desktop_closes_lifecycle_lock_in_wechat_child(self) -> None:
        script = (
            ROOT
            / "agentic_tools"
            / "wechat_gui_agent"
            / "scripts"
            / "wechat_virtual_desktop.sh"
        ).read_text(encoding="utf-8")

        self.assertIn("setsid -f /usr/bin/wechat 9>&-", script)

    def test_old_unlocked_sender_file_is_not_treated_as_stall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "sender.lock"
            lock.touch()
            result = guard.sender_lock_health(lock, max_holder_seconds=1)

        self.assertTrue(result["ok"])
        self.assertFalse(result["held"])
        self.assertEqual(result["state"], "free")

    def test_queue_health_flags_only_current_stale_active_tasks(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            rows = [
                {
                    "id": "old-active",
                    "status": "in_progress",
                    "claimed_at": "2026-07-22T06:00:00+00:00",
                },
                {
                    "id": "recent-pending",
                    "status": "pending",
                    "created_at": "2026-07-22T11:59:30+00:00",
                },
                {
                    "id": "terminal",
                    "status": "done",
                    "created_at": "2026-07-01T00:00:00+00:00",
                },
            ]
            queue.write_text(
                "\n".join(json.dumps(item) for item in rows) + "\n",
                encoding="utf-8",
            )
            result = guard.queue_health(
                queue,
                now=now,
                stale_active_seconds=3600,
                stale_pending_seconds=3600,
            )

        self.assertEqual(result["active"], 2)
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["stale_ids"], ["old-active"])

    def test_queue_health_preserves_unicode_newlines_in_json_strings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text(json.dumps({"id": "done", "status": "done",
                                        "request": "one\u2028two\u2029three"},
                                       ensure_ascii=False) + "\n\n", encoding="utf-8")
            result = guard.queue_health(queue)
        self.assertTrue(result["ok"])
        self.assertEqual(result["task_count"], 1)
        self.assertEqual(result["invalid_lines"], 0)

    def test_source_blocker_visible_without_restarting_or_replaying_transport(self) -> None:
        legacy = {"id": "old", "status": "done", "result": {"files": []},
                  "route_decision": {"route_kind": "file_download_or_save", "delivery_mode": "chat_attachment"},
                  "preflight": {"shipinhao_media_transcript": {"status": "failed", "profile": {"object_id": "x"}}}}
        rows = [legacy, {"id": "new", "status": "source_blocked"},
                {**legacy, "id": "recovered", "result": {"files": ["recovered.mp4"]}}]
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text("\n".join(json.dumps(row) for row in rows))
            result = guard.queue_health(queue)
        self.assertEqual(result["source_blocked_ids"], ["old", "new"])
        self.assertEqual(result["source_blocked_count"], 2)
        self.assertTrue(result["ok"])
        self.assertIsNone(guard.queue_health_issue("wechat", result))

    def test_recent_outcome_review_is_distinct_from_transport_repair(self) -> None:
        now = datetime(2026, 12, 17, 13, 0, tzinfo=timezone.utc)
        rows = [
            {"id": state, "status": state, "completed_at": "2026-12-16T13:30:00+00:00"}
            for state in ("send_uncertain", "worker_failed", "source_blocked", "done")
        ]
        rows.append({"id": "old", "status": "send_uncertain", "completed_at": "2026-12-01T12:00:00Z"})
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text("\n".join(json.dumps(row) for row in rows))
            result = guard.queue_health(queue, now=now)
        self.assertTrue(result["ok"])
        self.assertIsNone(guard.queue_health_issue("wechat", result))
        self.assertTrue(result["outcome_review"]["needs_review"])
        self.assertEqual(result["outcome_review"]["task_ids"], {
            "delivery_unverified": ["send_uncertain"],
            "execution_failed": ["worker_failed"],
            "source_blocked": ["source_blocked"],
        })

    def test_queue_health_uses_reprocess_time_for_recovered_pending_task(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text(
                json.dumps(
                    {
                        "id": "recovered-pending",
                        "status": "pending",
                        "created_at": "2026-07-21T06:00:00+00:00",
                        "reprocess_requested_at": "2026-07-22T11:59:30+00:00",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            result = guard.queue_health(
                queue,
                now=now,
                stale_active_seconds=3600,
                stale_pending_seconds=3600,
            )

        self.assertEqual(result["active"], 1)
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["oldest_active_seconds"], 30)
        self.assertEqual(result["stale_ids"], [])

    def test_queue_health_flags_recent_terminal_worker_failure(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text(
                json.dumps(
                    {
                        "id": "failed-recent",
                        "status": "worker_failed",
                        "completed_at": "2026-07-22T11:30:00+00:00",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            result = guard.queue_health(queue, now=now)

        self.assertFalse(result["ok"])
        self.assertEqual(result["recent_failed_ids"], ["failed-recent"])
        self.assertEqual(guard.queue_health_issue("wechat", result)["code"], "wechat_queue_failed")

    def test_deferred_file_delivery_is_not_healthy_or_abandoned(self) -> None:
        now = datetime(2026, 9, 5, 8, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text(json.dumps({
                "id": "unsent-file", "status": "send_deferred_artifact",
                "last_send_attempt_at": "2026-09-05T07:55:00+00:00",
            }) + "\n")
            result = guard.queue_health(queue, now=now)
            self.assertFalse(result["ok"])
            self.assertEqual(result["deferred_delivery_ids"], ["unsent-file"])
            self.assertEqual(guard.queue_health_issue("wechat", result)["code"], "wechat_queue_delivery_pending")
            self.assertEqual(json.loads(queue.read_text())["status"], "send_deferred_artifact")

    def test_queue_health_aggregation_never_hides_a_failure(self) -> None:
        self.assertIsNone(guard.queue_health_issue("wecom", {"ok": True}))
        for state in ({"ok": False, "error": "unreadable"}, {"ok": False, "invalid_lines": 1}):
            self.assertEqual(guard.queue_health_issue("wecom", state)["code"], "wecom_queue_invalid")

    def test_queue_health_ignores_delivered_proactive_inspiration_failure(self) -> None:
        now = datetime(2026, 8, 11, 9, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text(
                json.dumps(
                    {
                        "id": "wecom-inspiration-202608111400-member",
                        "status": "worker_failed",
                        "coverage_status": "unresolved_after_retry",
                        "completed_at": "2026-08-11T08:30:00+00:00",
                        "group_inspiration": {"interval_seconds": 10800},
                        "wecom_delivery": {
                            "status": "sent",
                            "sent_messages": [{"part": 1}],
                            "pending_messages": [],
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            result = guard.queue_health(queue, now=now)

        self.assertTrue(result["ok"])
        self.assertEqual(result["recent_failed_ids"], [])
        self.assertEqual(result["coverage_unresolved_ids"], [])
        self.assertEqual(result["historical_coverage_unresolved_count"], 0)

    def test_queue_health_keeps_undelivered_proactive_inspiration_failure(self) -> None:
        now = datetime(2026, 8, 11, 9, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text(
                json.dumps(
                    {
                        "id": "wecom-inspiration-202608111400-member",
                        "status": "worker_failed",
                        "coverage_status": "unresolved_after_retry",
                        "completed_at": "2026-08-11T08:30:00+00:00",
                        "group_inspiration": {"interval_seconds": 10800},
                        "wecom_delivery": {
                            "status": "deferred",
                            "sent_messages": [],
                            "pending_messages": [{"part": 1}],
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            result = guard.queue_health(queue, now=now)

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["recent_failed_ids"],
            ["wecom-inspiration-202608111400-member"],
        )
        self.assertEqual(
            result["coverage_unresolved_ids"],
            ["wecom-inspiration-202608111400-member"],
        )

    def test_queue_health_supersedes_failed_inspiration_after_later_delivery(self) -> None:
        now = datetime(2026, 8, 24, 9, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            rows = [
                {
                    "id": "wecom-inspiration-202608241124-member",
                    "chat": "wecom:group:labagent",
                    "status": "worker_failed",
                    "coverage_status": "unresolved_after_retry",
                    "completed_at": "2026-08-24T03:26:58+00:00",
                    "group_inspiration": {"interval_seconds": 10800},
                },
                {
                    "id": "wecom-inspiration-202608241623-member",
                    "chat": "wecom:group:labagent",
                    "status": "done",
                    "completed_at": "2026-08-24T08:25:29+00:00",
                    "group_inspiration": {"interval_seconds": 10800},
                    "wecom_delivery": {
                        "status": "sent",
                        "sent_messages": [{"part": 1}],
                        "pending_messages": [],
                    },
                },
            ]
            queue.write_text(
                "\n".join(json.dumps(item) for item in rows) + "\n",
                encoding="utf-8",
            )

            result = guard.queue_health(queue, now=now)

        self.assertTrue(result["ok"])
        self.assertEqual(result["recent_failed_ids"], [])
        self.assertEqual(result["coverage_unresolved_ids"], [])
        self.assertEqual(
            result["superseded_failed_ids"],
            ["wecom-inspiration-202608241124-member"],
        )

    def test_queue_health_requires_verified_later_inspiration_delivery(self) -> None:
        now = datetime(2026, 8, 24, 9, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            rows = [
                {
                    "id": "wecom-inspiration-202608241124-member",
                    "chat": "wecom:group:labagent",
                    "status": "worker_failed",
                    "completed_at": "2026-08-24T03:26:58+00:00",
                    "group_inspiration": {"interval_seconds": 10800},
                },
                {
                    "id": "wecom-inspiration-202608241623-member",
                    "chat": "wecom:group:labagent",
                    "status": "done",
                    "completed_at": "2026-08-24T08:25:29+00:00",
                    "group_inspiration": {"interval_seconds": 10800},
                    "wecom_delivery": {
                        "status": "deferred",
                        "sent_messages": [],
                        "pending_messages": [{"part": 1}],
                    },
                },
            ]
            queue.write_text(
                "\n".join(json.dumps(item) for item in rows) + "\n",
                encoding="utf-8",
            )

            result = guard.queue_health(queue, now=now)

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["recent_failed_ids"],
            ["wecom-inspiration-202608241124-member"],
        )
        self.assertEqual(result["superseded_failed_ids"], [])

    def test_queue_health_exposes_numbered_messages_unresolved_after_retry(self) -> None:
        now = datetime(2026, 7, 30, 8, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text(
                json.dumps(
                    {
                        "id": "message-42",
                        "status": "done",
                        "coverage_status": "unresolved_after_retry",
                        "completed_at": "2026-07-30T07:30:00+00:00",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            result = guard.queue_health(queue, now=now)

        self.assertFalse(result["ok"])
        self.assertEqual(result["coverage_unresolved_ids"], ["message-42"])

    def test_queue_health_keeps_old_unresolved_coverage_as_audit_only(self) -> None:
        now = datetime(2026, 7, 30, 8, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text(
                json.dumps(
                    {
                        "id": "historical-message",
                        "status": "worker_failed",
                        "coverage_status": "unresolved_after_retry",
                        "completed_at": "2026-07-29T23:00:00+00:00",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            result = guard.queue_health(queue, now=now)

        self.assertTrue(result["ok"])
        self.assertEqual(result["coverage_unresolved_ids"], [])
        self.assertEqual(result["historical_coverage_unresolved_count"], 1)
        self.assertEqual(
            result["historical_coverage_unresolved_ids"],
            ["historical-message"],
        )
        self.assertEqual(
            result["historical_coverage_categories"],
            {"worker_failed": 1},
        )

    def test_queue_health_classifies_historical_coverage_without_replaying_it(self) -> None:
        now = datetime(2026, 7, 30, 8, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            rows = [
                {
                    "id": "delivered",
                    "status": "done",
                    "coverage_status": "unresolved_after_retry",
                    "completed_at": "2026-07-29T20:00:00+00:00",
                    "wecom_delivery": {"status": "sent"},
                },
                {
                    "id": "expired",
                    "status": "send_expired",
                    "coverage_status": "unresolved_after_retry",
                    "completed_at": "2026-07-29T20:00:00+00:00",
                },
                {
                    "id": "failed",
                    "status": "worker_failed",
                    "coverage_status": "unresolved_after_retry",
                    "completed_at": "2026-07-29T20:00:00+00:00",
                },
            ]
            queue.write_text(
                "\n".join(json.dumps(row) for row in rows) + "\n",
                encoding="utf-8",
            )

            result = guard.queue_health(queue, now=now)

        self.assertTrue(result["ok"])
        self.assertEqual(result["active"], 0)
        self.assertEqual(result["coverage_unresolved_ids"], [])
        self.assertEqual(
            result["historical_coverage_categories"],
            {
                "delivered_unverified": 1,
                "delivery_expired": 1,
                "worker_failed": 1,
            },
        )

    def test_gui_timeout_health_ignores_failure_before_client_restart(self) -> None:
        now = datetime(2026, 7, 28, 16, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text(
                json.dumps(
                    {
                        "id": "old-timeout",
                        "status": "send_deferred_locked",
                        "last_send_attempt_at": "2026-07-28T15:55:00+00:00",
                        "send_deferred_reason": "gui_send_timeout",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            result = guard.recent_wechat_gui_timeout_health(
                queue,
                now=now,
                client_started_at=now - timedelta(minutes=2),
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["task_ids"], [])

    def test_gui_timeout_health_flags_failure_against_current_client(self) -> None:
        now = datetime(2026, 7, 28, 16, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text(
                json.dumps(
                    {
                        "id": "current-timeout",
                        "status": "send_deferred_locked",
                        "last_send_attempt_at": "2026-07-28T15:59:30+00:00",
                        "file_send_errors": [
                            {"error": "WECHAT_SEND_TIMEOUT: GUI sender exceeded 115 seconds"}
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            result = guard.recent_wechat_gui_timeout_health(
                queue,
                now=now,
                client_started_at=now - timedelta(minutes=5),
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["task_ids"], ["current-timeout"])

    def test_file_picker_failure_remains_visible_after_queue_expiry(self) -> None:
        now = datetime(2026, 9, 5, 11, 0, tzinfo=timezone.utc)
        failed = {
            "id": "downloaded-not-sent", "status": "send_expired",
            "last_send_attempt_at": "2026-09-05T09:00:00+00:00",
            "file_send_errors": [{"error": "WECHAT_FILE_CHOOSER_NOT_OPEN: no picker"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text(json.dumps(failed) + "\n", encoding="utf-8")
            result = guard.recent_wechat_gui_timeout_health(
                queue, now=now, client_started_at=now - timedelta(hours=5),
            )
        self.assertTrue(result["ok"])
        self.assertFalse(result["artifact_delivery_ok"])
        self.assertEqual(result["task_ids"], [])
        self.assertEqual(result["artifact_failure_task_ids"], ["downloaded-not-sent"])
        snapshot = {"issues": [{"code": "wechat_artifact_delivery_failed", "severity": "degraded"}]}
        with mock.patch.object(guard, "run_repair") as restart:
            self.assertEqual(guard.perform_repairs(snapshot, {}, consecutive_failures=1, cooldown_seconds=0,
                                                  max_sender_seconds=180), [])
        restart.assert_not_called()

    def test_later_verified_file_send_or_client_restart_resolves_picker_health(self) -> None:
        now = datetime(2026, 9, 5, 11, 0, tzinfo=timezone.utc)
        failed = {
            "id": "failed", "status": "send_expired",
            "last_send_attempt_at": "2026-09-05T09:00:00+00:00",
            "file_send_errors": [{"error": "WECHAT_FILE_CHOOSER_NOT_OPEN"}],
        }
        success = {
            "id": "later", "status": "done", "completed_at": "2026-09-05T10:00:00+00:00",
            "sent_file_paths": ["verified-report.pdf"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text(json.dumps(failed) + "\n" + json.dumps(success) + "\n", encoding="utf-8")
            result = guard.recent_wechat_gui_timeout_health(
                queue, now=now, client_started_at=now - timedelta(hours=5),
            )
            self.assertTrue(result["artifact_delivery_ok"])
            queue.write_text(json.dumps(failed) + "\n", encoding="utf-8")
            result = guard.recent_wechat_gui_timeout_health(
                queue, now=now, client_started_at=now - timedelta(minutes=10),
            )
            self.assertTrue(result["artifact_delivery_ok"])

    def test_text_reply_does_not_prove_file_picker_recovered(self) -> None:
        now = datetime(2026, 9, 5, 11, 0, tzinfo=timezone.utc)
        rows = [{"id": "failed", "status": "send_expired",
                 "last_send_attempt_at": "2026-09-05T09:00:00+00:00",
                 "send_errors": ["WECHAT_FILE_PICKER_DID_NOT_RETURN"]},
                {"id": "reply", "status": "done", "completed_at": "2026-09-05T10:00:00+00:00",
                 "result": {"message": "A text reply", "files": ["not-verified.pdf"]}}]
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            queue.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
            result = guard.recent_wechat_gui_timeout_health(
                queue, now=now, client_started_at=now - timedelta(hours=5),
            )
        self.assertFalse(result["artifact_delivery_ok"])

    def test_gui_timeout_health_includes_daily_scheduler_delivery(self) -> None:
        now = datetime(2026, 7, 29, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = root / "queue.jsonl"
            queue.write_text("", encoding="utf-8")
            scheduler = root / "organizer-delivery.json"
            scheduler.write_text(
                json.dumps(
                    {
                        "status": "delivery_failed",
                        "updated_at": "2026-07-29T10:59:00+08:00",
                        "send": {
                            "errors": [
                                "WECHAT_SEND_TIMEOUT: GUI sender exceeded 115 seconds"
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )

            result = guard.recent_wechat_gui_timeout_health(
                queue,
                now=now,
                client_started_at=now - timedelta(hours=1),
                scheduler_state_paths=(scheduler,),
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["task_ids"], ["scheduler:organizer-delivery"])

    def test_gui_timeout_health_includes_echomind_title_guard_failure(self) -> None:
        now = datetime(2026, 9, 3, 0, 16, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = root / "queue.jsonl"
            queue.write_text("", encoding="utf-8")
            scheduler = root / "echomind-language-schedule.state.json"
            scheduler.write_text(
                json.dumps(
                    {
                        "scheduler_phase": "lesson_retry_wait",
                        "last_delivery_error_at": "2026-09-03T00:15:48+00:00",
                        "last_delivery_error": (
                            "RuntimeError: Opened chat title guard failed for "
                            "EchoMind: OCR='Shares'."
                        ),
                        "pending_lesson": {"delivery_attempts": 1},
                    }
                ),
                encoding="utf-8",
            )

            result = guard.recent_wechat_gui_timeout_health(
                queue,
                now=now,
                client_started_at=now - timedelta(hours=1),
                scheduler_state_paths=(scheduler,),
            )

        self.assertFalse(result["ok"])
        self.assertEqual(
            result["task_ids"],
            ["scheduler:echomind-language-schedule.state"],
        )

    def test_gui_timeout_health_ignores_echomind_failure_before_restart(self) -> None:
        now = datetime(2026, 9, 3, 0, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = root / "queue.jsonl"
            queue.write_text("", encoding="utf-8")
            scheduler = root / "echomind-language-schedule.state.json"
            scheduler.write_text(
                json.dumps(
                    {
                        "last_delivery_error_at": "2026-09-03T00:15:48+00:00",
                        "last_delivery_error": "Opened chat title guard failed for EchoMind",
                    }
                ),
                encoding="utf-8",
            )

            result = guard.recent_wechat_gui_timeout_health(
                queue,
                now=now,
                client_started_at=now - timedelta(minutes=6),
                scheduler_state_paths=(scheduler,),
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["task_ids"], [])

    def test_tmux_snapshot_filters_exact_session_and_keeps_all_windows(self) -> None:
        original = guard.run_command
        try:
            guard.run_command = lambda *_args, **_kwargs: subprocess.CompletedProcess(  # type: ignore[assignment]
                [],
                0,
                "wanted\tworker\t0\t101\tpython3\n"
                "other\tworker\t0\t102\tpython3\n"
                "wanted\tdirect-name.with-dot-\t0\t103\tbash\n",
                "",
            )
            result = guard.tmux_snapshot("wanted")
        finally:
            guard.run_command = original  # type: ignore[assignment]

        self.assertTrue(result["running"])
        self.assertEqual(set(result["windows"]), {"worker", "direct-name.with-dot-"})

    def test_officially_unsupported_wecom_cli_is_optional(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            state = Path(tmp) / "state.json"
            config.write_text('{"enabled": true}\n', encoding="utf-8")
            state.write_text(
                json.dumps(
                    {
                        "state": "message_permission_unavailable",
                        "msg_permission": False,
                        "last_error": "当前企业暂不支持授权机器人消息使用权限",
                    }
                ),
                encoding="utf-8",
            )

            result = guard.cli_transport_health(config, state)

        self.assertTrue(result["enabled"])
        self.assertFalse(result["required"])
        self.assertFalse(result["official_message_permission"])

    def test_direct_monitor_health_uses_loop_heartbeat_not_message_age(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            healthy_state = private / "healthy.state.json"
            stale_state = private / "stale.state.json"
            healthy_state.write_text('{"last_loop_at":"2026-07-22T11:59:50+00:00"}', encoding="utf-8")
            stale_state.write_text('{"last_loop_at":"2026-07-22T11:00:00+00:00"}', encoding="utf-8")
            (private / "healthy-direct-chatops.local.json").write_text(
                json.dumps({"state_path": str(healthy_state), "poll_seconds": 0.8}),
                encoding="utf-8",
            )
            (private / "stale-direct-chatops.local.json").write_text(
                json.dumps({"state_path": str(stale_state), "poll_seconds": 0.8}),
                encoding="utf-8",
            )

            result = guard.direct_monitor_health(private_dir=private, now=now)

        self.assertFalse(result["ok"])
        self.assertEqual(result["configured"], 2)
        self.assertEqual(result["healthy"], 1)
        self.assertEqual(result["stale_configs"], ["stale-direct-chatops.local.json"])

    def test_client_health_uses_terminal_state_and_retry_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "watchdog.json"
            state_path.write_text(
                json.dumps(
                    {
                        "desktop": {"status": "locked"},
                        "after": {"status": "entry_required"},
                        "retry_after_seconds": 300,
                    }
                ),
                encoding="utf-8",
            )
            modified = datetime.fromtimestamp(state_path.stat().st_mtime, tz=timezone.utc)
            result = guard.wechat_client_health(
                state_path,
                now=modified + timedelta(seconds=180),
                max_age_seconds=90,
            )

        self.assertFalse(result["ok"])
        self.assertFalse(result["available"])
        self.assertEqual(result["status"], "entry_required")
        self.assertEqual(result["reason"], "login_required")
        self.assertEqual(result["state_valid_for_seconds"], 330)

    def test_fresh_monitor_heartbeat_is_blocked_by_logged_out_client(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            state = private / "healthy.state.json"
            state.write_text(
                '{"last_loop_at":"2026-07-22T11:59:50+00:00"}',
                encoding="utf-8",
            )
            (private / "healthy-direct-chatops.local.json").write_text(
                json.dumps({"state_path": str(state), "poll_seconds": 0.8}),
                encoding="utf-8",
            )

            result = guard.direct_monitor_health(
                private_dir=private,
                now=now,
                client={"available": False, "status": "entry_required"},
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["healthy"], 0)
        self.assertEqual(result["heartbeat_healthy"], 1)
        self.assertEqual(result["stale_configs"], [])
        self.assertEqual(
            result["client_blocked_configs"],
            ["healthy-direct-chatops.local.json"],
        )
        self.assertEqual(result["monitors"][0]["state"], "client_unavailable")

    def test_direct_monitor_health_does_not_kill_bounded_inflight_agent_turn(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            state = private / "processing.state.json"
            state.write_text(
                json.dumps(
                    {
                        "last_loop_at": "2026-07-22T11:55:00+00:00",
                        "inflight_local_ids": [710],
                        "inflight_started_at": "2026-07-22T11:59:00+00:00",
                    }
                ),
                encoding="utf-8",
            )
            (private / "processing-direct-chatops.local.json").write_text(
                json.dumps({"state_path": str(state), "poll_seconds": 0.8}),
                encoding="utf-8",
            )

            result = guard.direct_monitor_health(
                private_dir=private,
                now=now,
                processing_stale_seconds=600,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["monitors"][0]["state"], "processing")
        self.assertEqual(result["monitors"][0]["inflight_count"], 1)

    def test_schedule_health_detects_stale_labagent_heartbeat(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:59:30+00:00",
                    ),
                ),
            ):
                healthy = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                    labagent_stale_seconds=60,
                )
                stale = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=datetime(2026, 7, 22, 12, 2, tzinfo=timezone.utc),
                    labagent_stale_seconds=60,
                )

        self.assertTrue(healthy["labagent_idle_inspiration"]["ok"])
        self.assertFalse(stale["labagent_idle_inspiration"]["ok"])
        self.assertFalse(stale["ok"])

    def test_schedule_health_detects_live_tmux_with_stale_echomind_heartbeat(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:30:00+00:00",
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertFalse(result["echomind"]["ok"])
        self.assertFalse(result["ok"])

    def test_schedule_health_does_not_kill_bounded_daily_pdf_generation(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:40:00+00:00",
                        echomind_phase="daily_pdf_running",
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertTrue(result["echomind"]["ok"])
        self.assertEqual(
            result["echomind"]["stale_after_seconds"],
            guard.ECHOMIND_DAILY_PDF_RUNNING_STALE_SECONDS,
        )
        self.assertTrue(result["ok"])

    def test_schedule_health_detects_pending_echomind_daily_pdf(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:59:30+00:00",
                        echomind_pending_daily_pdf=True,
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertFalse(result["echomind"]["ok"])
        self.assertTrue(result["echomind"]["pending_daily_pdf"])
        self.assertTrue(result["echomind"]["pending_delivery"])
        self.assertFalse(result["ok"])

    def test_schedule_health_graces_fresh_pending_echomind_daily_pdf(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:59:30+00:00",
                        echomind_pending_daily_pdf=True,
                        echomind_pending_daily_pdf_generated_at=(
                            "2026-07-22T11:58:00+00:00"
                        ),
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertTrue(result["echomind"]["ok"])
        self.assertTrue(result["echomind"]["pending_daily_pdf"])
        self.assertFalse(result["echomind"]["pending_daily_pdf_actionable"])
        self.assertEqual(result["echomind"]["pending_daily_pdf_age_seconds"], 120)
        self.assertTrue(result["ok"])

    def test_schedule_health_graces_pending_daily_pdf_until_scheduler_retry(self) -> None:
        now = datetime(2026, 7, 22, 12, 20, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T12:19:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T12:19:30+00:00",
                        echomind_pending_daily_pdf=True,
                        echomind_pending_daily_pdf_generated_at=(
                            "2026-07-22T12:05:00+00:00"
                        ),
                        echomind_last_daily_pdf_attempt_at=(
                            "2026-07-22T12:00:00+00:00"
                        ),
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertTrue(result["echomind"]["ok"])
        self.assertTrue(result["echomind"]["pending_daily_pdf_retry_pending"])
        self.assertFalse(result["echomind"]["pending_daily_pdf_actionable"])
        self.assertEqual(
            result["echomind"]["pending_daily_pdf_next_attempt_at"],
            "2026-07-22T12:30:00+00:00",
        )
        self.assertTrue(result["ok"])

    def test_schedule_health_exposes_quality_repair_retry_without_pending_pdf(self) -> None:
        now = datetime(2026, 7, 22, 12, 20, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T12:19:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T12:19:30+00:00",
                        echomind_last_daily_pdf_attempt_date="2026-07-21",
                        echomind_last_daily_pdf_attempt_at=(
                            "2026-07-22T12:00:00+00:00"
                        ),
                        echomind_last_daily_pdf_error="content quality rejected",
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertTrue(result["echomind"]["ok"])
        self.assertFalse(result["echomind"]["pending_daily_pdf"])
        self.assertTrue(
            result["echomind"]["daily_pdf_generation_retry_active"]
        )
        self.assertTrue(result["echomind"]["pending_daily_pdf_retry_pending"])
        self.assertEqual(
            result["echomind"]["pending_daily_pdf_next_attempt_at"],
            "2026-07-22T12:30:00+00:00",
        )

    def test_schedule_health_graces_fresh_pending_echomind_lesson(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:59:30+00:00",
                        echomind_pending_lesson=True,
                        echomind_pending_lesson_generated_at=(
                            "2026-07-22T11:58:00+00:00"
                        ),
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertTrue(result["echomind"]["ok"])
        self.assertTrue(result["echomind"]["pending_lesson"])
        self.assertFalse(result["echomind"]["pending_lesson_actionable"])
        self.assertEqual(result["echomind"]["pending_lesson_age_seconds"], 120)
        self.assertTrue(result["ok"])

    def test_schedule_health_waits_for_fresh_lesson_delivery_attempt(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:58:30+00:00",
                        echomind_pending_lesson=True,
                        echomind_pending_lesson_generated_at=(
                            "2026-07-22T11:00:00+00:00"
                        ),
                        echomind_phase="lesson_delivery_attempt",
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertTrue(result["echomind"]["ok"])
        self.assertTrue(result["echomind"]["pending_lesson_in_progress"])
        self.assertFalse(result["echomind"]["pending_lesson_actionable"])

    def test_schedule_health_flags_stale_lesson_delivery_attempt(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:00:00+00:00",
                        echomind_pending_lesson=True,
                        echomind_pending_lesson_generated_at=(
                            "2026-07-22T11:00:00+00:00"
                        ),
                        echomind_phase="lesson_delivery_attempt",
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertFalse(result["echomind"]["ok"])
        self.assertFalse(result["echomind"]["pending_lesson_in_progress"])
        self.assertTrue(result["echomind"]["pending_lesson_actionable"])

    def test_schedule_health_defers_pending_lesson_during_quiet_hours(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:59:30+00:00",
                        echomind_pending_lesson=True,
                        echomind_pending_lesson_generated_at=(
                            "2026-07-22T06:00:00+00:00"
                        ),
                        echomind_phase="quiet_hours",
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertTrue(result["echomind"]["ok"])
        self.assertTrue(
            result["echomind"]["pending_lesson_quiet_hours_deferred"]
        )
        self.assertFalse(result["echomind"]["pending_lesson_actionable"])
        self.assertTrue(result["ok"])

    def test_schedule_health_waits_for_persisted_lesson_retry(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:59:30+00:00",
                        echomind_pending_lesson=True,
                        echomind_pending_lesson_generated_at=(
                            "2026-07-22T06:00:00+00:00"
                        ),
                        echomind_pending_lesson_next_attempt_at=(
                            "2026-07-22T12:30:00+00:00"
                        ),
                        echomind_phase="lesson_retry_wait",
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertTrue(result["echomind"]["ok"])
        self.assertTrue(result["echomind"]["pending_lesson_retry_pending"])
        self.assertFalse(result["echomind"]["pending_lesson_actionable"])

    def test_schedule_health_detects_overdue_career_and_memo_delivery(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:59:30+00:00",
                        career_overdue=True,
                        organizer_overdue=True,
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertFalse(result["career_daily"]["ok"])
        self.assertTrue(result["career_daily"]["career_overdue"])
        self.assertTrue(result["career_daily"]["organizer_overdue"])
        self.assertFalse(result["ok"])

    def test_lesson_retry_cannot_hide_multiday_stall(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(json.dumps({"checked_at": now.isoformat(), "status": "ok"}))
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(guard, "read_json", side_effect=schedule_state_reader(
                    echo_last_loop_at="2026-07-22T11:59:30+00:00",
                    echomind_pending_lesson=True,
                    echomind_pending_lesson_generated_at="2026-07-01T06:00:00+00:00",
                    echomind_pending_lesson_next_attempt_at="2026-07-22T16:00:00+00:00",
                    echomind_phase="lesson_retry_wait",
                )),
            ):
                result = guard.schedule_health(labagent_heartbeat=heartbeat, now=now)
        self.assertFalse(result["echomind"]["ok"])
        self.assertTrue(result["echomind"]["pending_lesson_retry_pending"])
        self.assertTrue(result["echomind"]["pending_lesson_retry_stalled"])
        self.assertTrue(result["echomind"]["pending_lesson_actionable"])

    def test_schedule_health_waits_for_persisted_delivery_retry(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps(
                    {"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:59:30+00:00",
                        career_overdue=True,
                        organizer_overdue=True,
                        career_next_attempt_at="2026-07-22T12:15:00+00:00",
                        organizer_next_attempt_at="2026-07-22T12:30:00+00:00",
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertTrue(result["career_daily"]["ok"])
        self.assertFalse(result["career_daily"]["career_overdue"])
        self.assertFalse(result["career_daily"]["organizer_overdue"])
        self.assertTrue(result["career_daily"]["career_retry_pending"])
        self.assertTrue(result["career_daily"]["organizer_retry_pending"])
        self.assertTrue(result["ok"])

    def test_schedule_health_waits_for_fresh_in_progress_career_delivery(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps(
                    {"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:59:30+00:00",
                        career_last_loop_at="2026-07-22T11:58:30+00:00",
                        career_overdue=True,
                        career_phase="career_running",
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertTrue(result["career_daily"]["ok"])
        self.assertTrue(result["career_daily"]["career_in_progress"])
        self.assertFalse(result["career_daily"]["career_overdue"])

    def test_active_career_stage_suppresses_waiting_organizer_overdue_repair(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps({"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:59:30+00:00",
                        career_last_loop_at="2026-07-22T11:59:30+00:00",
                        career_overdue=True,
                        organizer_overdue=True,
                        career_phase="career_running",
                    ),
                ),
            ):
                result = guard.schedule_health(labagent_heartbeat=heartbeat, now=now)

        self.assertTrue(result["career_daily"]["ok"])
        self.assertTrue(result["career_daily"]["career_in_progress"])
        self.assertFalse(result["career_daily"]["career_overdue"])
        self.assertFalse(result["career_daily"]["organizer_overdue"])

    def test_schedule_health_flags_stale_in_progress_career_delivery(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / "daily.health.json"
            heartbeat.write_text(
                json.dumps(
                    {"checked_at": "2026-07-22T11:59:30+00:00", "status": "ok"}
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.object(guard, "tmux_session_live", return_value=True),
                mock.patch.object(
                    guard,
                    "read_json",
                    side_effect=schedule_state_reader(
                        echo_last_loop_at="2026-07-22T11:59:30+00:00",
                        career_last_loop_at="2026-07-22T11:00:00+00:00",
                        career_overdue=True,
                        career_phase="career_running",
                    ),
                ),
            ):
                result = guard.schedule_health(
                    labagent_heartbeat=heartbeat,
                    now=now,
                )

        self.assertFalse(result["career_daily"]["ok"])
        self.assertFalse(result["career_daily"]["career_in_progress"])
        self.assertTrue(result["career_daily"]["career_overdue"])

    def test_quota_alert_requires_terminal_exhaustion_not_successful_fallback(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.jsonl"
            rows = [
                {
                    "id": "fallback-succeeded",
                    "status": "done",
                    "completed_at": "2026-07-22T11:59:30+00:00",
                    "worker_result_exhausted": False,
                    "agent_session": {
                        "backend_attempts": [
                            {"backend": "codex", "failure_kind": "quota"},
                            {"backend": "aginti", "ok": True},
                        ]
                    },
                },
                {
                    "id": "all-fallbacks-exhausted",
                    "status": "worker_failed",
                    "completed_at": "2026-07-22T11:59:40+00:00",
                    "worker_result_exhausted": True,
                    "worker_policy_attempts": [{"result_excerpt": "out of quota"}],
                },
            ]
            queue.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

            result = guard.recent_terminal_agent_failures((queue,), now=now)

        self.assertFalse(result["ok"])
        self.assertEqual(result["quota_failure_ids"], ["all-fallbacks-exhausted"])

    def test_serious_alert_is_state_transition_deduplicated(self) -> None:
        snapshot = {
            "issues": [
                {
                    "code": "wechat_direct_monitor_stalled",
                    "severity": "critical",
                    "detail": "one stale monitor",
                }
            ]
        }
        state = {"fault_counts": {"wechat_direct_monitor_stalled": 3}}
        with mock.patch.object(guard, "send_health_alert", return_value={"ok": True}) as sender:
            first = guard.maybe_alert(
                snapshot,
                state,
                transport="wecom-android",
                chat="LabAgent",
                consecutive_failures=3,
                cooldown_seconds=0,
            )
            second = guard.maybe_alert(
                snapshot,
                state,
                transport="wecom-android",
                chat="LabAgent",
                consecutive_failures=3,
                cooldown_seconds=0,
            )

        self.assertEqual(first["status"], "sent")
        self.assertEqual(second["status"], "deduplicated")
        sender.assert_called_once()

    def test_repair_requires_repeated_fault_and_respects_cooldown(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        state = {"fault_counts": {"android_endpoint_down": 1}}
        self.assertFalse(
            guard.repair_due(
                "android_endpoint_down",
                state,
                consecutive_failures=2,
                cooldown_seconds=300,
                now=now,
            )
        )
        state["fault_counts"]["android_endpoint_down"] = 2
        self.assertTrue(
            guard.repair_due(
                "android_endpoint_down",
                state,
                consecutive_failures=2,
                cooldown_seconds=300,
                now=now,
            )
        )
        state["last_repair_at"] = {"android_endpoint_down": "2026-07-22T11:59:00+00:00"}
        self.assertFalse(
            guard.repair_due(
                "android_endpoint_down",
                state,
                consecutive_failures=2,
                cooldown_seconds=300,
                now=now,
            )
        )

    def test_android_poll_stall_uses_android_relay_repair(self) -> None:
        snapshot = {
            "issues": [
                {
                    "code": "android_poll_stalled",
                    "severity": "degraded",
                    "detail": "surface=anr, failures=2",
                }
            ]
        }
        state = {"fault_counts": {"android_poll_stalled": 2}}
        with mock.patch.object(
            guard,
            "run_repair",
            return_value={"label": "android_relay", "ok": True},
        ) as repair:
            result = guard.perform_repairs(
                snapshot,
                state,
                consecutive_failures=2,
                cooldown_seconds=300,
                max_sender_seconds=180,
            )

        self.assertEqual(result, [{"label": "android_relay", "ok": True}])
        repair.assert_called_once_with(
            "android_relay",
            [str(guard.WECOM_SUPERVISOR), "android-restart"],
        )

    def test_live_android_relay_is_not_restarted_for_native_foreground_failure(self) -> None:
        snapshot = {
            "issues": [
                {
                    "code": "android_poll_stalled",
                    "severity": "degraded",
                    "detail": "surface=unavailable, failures=3",
                }
            ],
            "android": {
                "endpoint_reachable": True,
                "poll_stale": False,
                "poll_in_progress": False,
                "last_poll_error": "BridgeError: WeCom did not reach the foreground",
            },
        }
        state = {"fault_counts": {"android_poll_stalled": 2}}
        with mock.patch.object(guard, "run_repair") as repair:
            result = guard.perform_repairs(
                snapshot,
                state,
                consecutive_failures=2,
                cooldown_seconds=300,
                max_sender_seconds=180,
            )

        self.assertEqual(result, [])
        repair.assert_not_called()

    def test_live_android_relay_is_not_restarted_for_locked_keyguard(self) -> None:
        snapshot = {
            "issues": [
                {
                    "code": "android_poll_stalled",
                    "severity": "degraded",
                    "detail": "surface=other_app, failures=5",
                }
            ],
            "android": {
                "endpoint_reachable": True,
                "poll_stale": False,
                "poll_in_progress": False,
                "last_poll_error": "BridgeError: Android keyguard is locked",
            },
        }
        state = {"fault_counts": {"android_poll_stalled": 2}}
        with mock.patch.object(guard, "run_repair") as repair:
            result = guard.perform_repairs(
                snapshot,
                state,
                consecutive_failures=2,
                cooldown_seconds=300,
                max_sender_seconds=180,
            )

        self.assertEqual(result, [])
        repair.assert_not_called()

    def test_live_android_relay_is_not_restarted_during_authentication(self) -> None:
        snapshot = {
            "issues": [
                {
                    "code": "android_poll_stalled",
                    "severity": "degraded",
                    "detail": "surface=authentication, failures=3",
                }
            ],
            "android": {
                "endpoint_reachable": True,
                "poll_stale": False,
                "poll_in_progress": False,
                "last_poll_error": (
                    "BridgeError: WeCom authentication is in progress; "
                    "automated navigation is paused"
                ),
            },
        }
        state = {"fault_counts": {"android_poll_stalled": 2}}
        with mock.patch.object(guard, "run_repair") as repair:
            result = guard.perform_repairs(
                snapshot,
                state,
                consecutive_failures=2,
                cooldown_seconds=300,
                max_sender_seconds=180,
            )

        self.assertEqual(result, [])
        repair.assert_not_called()

    def test_live_android_relay_is_not_restarted_while_adb_is_unauthorized(self) -> None:
        snapshot = {
            "issues": [
                {
                    "code": "android_poll_stalled",
                    "severity": "degraded",
                    "detail": "surface=unavailable, failures=54",
                }
            ],
            "android": {
                "endpoint_reachable": True,
                "device_authorized": False,
                "poll_stale": False,
                "poll_in_progress": False,
                "last_poll_error": "BridgeError: command failed (adb): error: device unauthorized",
            },
        }
        state = {"fault_counts": {"android_poll_stalled": 54}}
        with mock.patch.object(guard, "run_repair") as repair:
            result = guard.perform_repairs(
                snapshot,
                state,
                consecutive_failures=2,
                cooldown_seconds=300,
                max_sender_seconds=180,
            )

        self.assertEqual(result, [])
        repair.assert_not_called()

    def test_live_android_relay_is_not_restarted_for_low_storage(self) -> None:
        snapshot = {
            "issues": [
                {
                    "code": "android_poll_stalled",
                    "severity": "degraded",
                    "detail": "surface=wecom_other, failures=3",
                }
            ],
            "android": {
                "endpoint_reachable": True,
                "poll_stale": False,
                "poll_in_progress": False,
                "last_poll_error": (
                    "BridgeError: Android /data storage is critically low"
                ),
            },
        }
        state = {"fault_counts": {"android_poll_stalled": 2}}
        with mock.patch.object(guard, "run_repair") as repair:
            result = guard.perform_repairs(
                snapshot,
                state,
                consecutive_failures=2,
                cooldown_seconds=300,
                max_sender_seconds=180,
            )

        self.assertEqual(result, [])
        repair.assert_not_called()

    def test_overdue_daily_delivery_restarts_only_career_scheduler(self) -> None:
        snapshot = {
            "issues": [
                {
                    "code": "schedule_memo_delivery_overdue",
                    "severity": "degraded",
                    "detail": "daily organizer PDF is overdue",
                }
            ]
        }
        state = {"fault_counts": {"schedule_memo_delivery_overdue": 2}}
        with mock.patch.object(
            guard,
            "run_repair",
            return_value={"label": "career_schedule", "ok": True},
        ) as repair:
            result = guard.perform_repairs(
                snapshot,
                state,
                consecutive_failures=2,
                cooldown_seconds=300,
                max_sender_seconds=180,
            )

        self.assertEqual(result, [{"label": "career_schedule", "ok": True}])
        repair.assert_called_once_with(
            "career_schedule",
            [str(guard.WECHAT_STACK), "restart-career"],
        )

    def test_android_serialized_gui_busy_is_not_a_stall_until_poll_is_stale(self) -> None:
        busy = {
            "poll_healthy": False,
            "poll_in_progress": True,
            "poll_stale": False,
            "surface_state": "polling",
            "consecutive_poll_failures": 1,
            "last_poll_error": "BridgeError: WECOM_ANDROID_BUSY: serialized GUI control exceeded 5.0s",
        }

        self.assertFalse(guard.android_poll_failure_is_actionable(busy))
        self.assertTrue(
            guard.android_poll_failure_is_actionable(
                {**busy, "poll_stale": True}
            )
        )
        self.assertTrue(
            guard.android_poll_failure_is_actionable(
                {**busy, "consecutive_poll_failures": 3}
            )
        )
        self.assertFalse(
            guard.android_poll_failure_is_actionable(
                {
                    **busy,
                    "consecutive_poll_failures": 12,
                    "external_control_active": True,
                    "external_control_purpose": "mix2s_dual_review",
                }
            )
        )
        self.assertTrue(
            guard.android_poll_failure_is_actionable(
                {**busy, "surface_state": "anr"}
            )
        )

    def test_current_client_gui_timeout_needs_explicit_restart_opt_in(self) -> None:
        snapshot = {
            "issues": [
                {
                    "code": "wechat_gui_delivery_stalled",
                    "severity": "degraded",
                    "detail": "one current-client timeout",
                }
            ]
        }
        state = {"fault_counts": {"wechat_gui_delivery_stalled": 2}}
        with mock.patch.dict(os.environ, {"WECHAT_ALLOW_AUTOMATIC_CLIENT_RESTART": "1"}), mock.patch("wechat_transport_selection.tiny11_enabled", return_value=False), mock.patch.object(
            guard,
            "run_repair",
            return_value={"label": "wechat_input_stalled", "ok": True},
        ) as repair:
            result = guard.perform_repairs(
                snapshot,
                state,
                consecutive_failures=2,
                cooldown_seconds=300,
                max_sender_seconds=180,
            )

        self.assertEqual(result, [{"label": "wechat_input_stalled", "ok": True}])
        repair.assert_called_once_with(
            "wechat_input_stalled",
            [str(guard.WECHAT_VIRTUAL_DESKTOP), "restart-client"],
        )

    def test_composer_failure_never_restarts_client_by_default(self) -> None:
        snapshot = {"issues": [{"code": "wechat_gui_delivery_stalled"}]}
        state = {"fault_counts": {"wechat_gui_delivery_stalled": 8}}
        with mock.patch.dict(os.environ, {"WECHAT_ALLOW_AUTOMATIC_CLIENT_RESTART": "0"}), \
                mock.patch("wechat_transport_selection.tiny11_enabled", return_value=False), \
                mock.patch.object(guard, "run_repair") as repair:
            result = guard.perform_repairs(
                snapshot, state, consecutive_failures=2,
                cooldown_seconds=300, max_sender_seconds=180,
            )
        self.assertEqual(result, [])
        repair.assert_not_called()

    def test_repair_agent_never_runs_for_healthy_poll(self) -> None:
        due, signature, codes = guard.repair_agent_due(
            {"ok": True, "issues": []},
            {"fault_counts": {}},
            consecutive_failures=4,
            cooldown_seconds=3600,
            now=datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc),
        )

        self.assertFalse(due)
        self.assertEqual(signature, "")
        self.assertEqual(codes, [])

    def test_repair_agent_requires_repeated_unresolved_incident_and_cooldown(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        snapshot = {
            "ok": False,
            "issues": [
                {
                    "code": "wechat_direct_monitor_stalled",
                    "severity": "critical",
                    "detail": "stale",
                }
            ],
        }
        state = {"fault_counts": {"wechat_direct_monitor_stalled": 4}}
        due, signature, codes = guard.repair_agent_due(
            snapshot,
            state,
            consecutive_failures=4,
            cooldown_seconds=3600,
            now=now,
        )
        self.assertTrue(due)
        self.assertEqual(codes, ["wechat_direct_monitor_stalled"])

        state.update(
            {
                "last_repair_agent_signature": signature,
                "last_repair_agent_attempt_at": "2026-07-22T11:59:30+00:00",
            }
        )
        due_again, _, _ = guard.repair_agent_due(
            snapshot,
            state,
            consecutive_failures=4,
            cooldown_seconds=3600,
            now=now,
        )
        self.assertFalse(due_again)

    def test_repair_agent_skips_login_and_unauthorized_adb_gates(self) -> None:
        now = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        snapshot = {
            "ok": False,
            "issues": [
                {
                    "code": "wechat_login_required",
                    "severity": "degraded",
                    "detail": "official WeChat client state is entry_required",
                },
                {
                    "code": "android_poll_stalled",
                    "severity": "degraded",
                    "detail": "surface=unavailable, failures=54",
                },
            ],
            "android": {
                "endpoint_reachable": True,
                "device_authorized": False,
                "last_poll_error": "BridgeError: command failed (adb): error: device unauthorized",
            },
        }
        state = {
            "fault_counts": {
                "wechat_login_required": 54,
                "android_poll_stalled": 54,
            }
        }

        due, signature, codes = guard.repair_agent_due(
            snapshot,
            state,
            consecutive_failures=4,
            cooldown_seconds=3600,
            now=now,
        )

        self.assertFalse(due)
        self.assertEqual(signature, "")
        self.assertEqual(codes, [])

    def test_repair_agent_escalates_only_on_explicit_marker(self) -> None:
        with mock.patch.object(
            guard,
            "run_repair_agent",
            side_effect=[
                {"ok": True, "escalation_requested": True, "reasoning_effort": "medium"},
                {"ok": True, "escalation_requested": False, "reasoning_effort": "high"},
            ],
        ) as runner:
            result = guard.run_repair_agent_with_escalation(
                {"issues": []},
                [],
                timeout_seconds=60,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(runner.call_count, 2)
        self.assertEqual(
            [call.kwargs["reasoning_effort"] for call in runner.call_args_list],
            ["medium", "high"],
        )

    def test_repair_agent_narrative_is_not_authoritative_health(self) -> None:
        result = guard.finalize_repair_agent_result(
            {
                "ok": True,
                "message_excerpt": "Android polling healthy.",
            },
            observed_issue_codes=["android_poll_stalled"],
            attempted_at="2026-07-22T12:00:00+00:00",
            verified_snapshot={
                "checked_at": "2026-07-22T12:00:05+00:00",
                "ok": False,
                "severity": "degraded",
                "issues": [
                    {
                        "code": "android_poll_stalled",
                        "severity": "degraded",
                    }
                ],
            },
        )

        self.assertEqual(result["status"], "unresolved")
        self.assertFalse(result["diagnostic_message_current_state_authoritative"])
        self.assertTrue(result["verification"]["current_state_authoritative"])
        self.assertFalse(result["verification"]["ok"])
        self.assertEqual(
            result["verification"]["issue_codes"],
            ["android_poll_stalled"],
        )

    def test_android_health_probe_preserves_poll_failure_evidence(self) -> None:
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(
            {
                "ok": False,
                "transport": "wecom_android",
                "device_authorized": True,
                "wecom_foreground": True,
                "surface_state": "anr",
                "poll_healthy": False,
                "consecutive_poll_failures": 7,
                "blocked_media_recoveries": 3,
                "external_control_active": True,
                "external_control_purpose": "mix2s_dual_review",
                "last_poll_error": "BridgeError: WeCom chat list is not visible",
            }
        ).encode()
        with mock.patch.object(guard.request, "urlopen", return_value=response):
            result = guard.probe_json_url("http://127.0.0.1:19581/health")

        self.assertTrue(result["endpoint_reachable"])
        self.assertFalse(result["poll_healthy"])
        self.assertEqual(result["surface_state"], "anr")
        self.assertEqual(result["consecutive_poll_failures"], 7)
        self.assertEqual(result["blocked_media_recoveries"], 3)
        self.assertTrue(result["external_control_active"])
        self.assertEqual(result["external_control_purpose"], "mix2s_dual_review")
        self.assertIn("chat list", result["last_poll_error"])

    def test_supervisors_use_idempotent_missing_window_repair(self) -> None:
        wechat = (
            ROOT
            / "agentic_tools"
            / "wechat_gui_agent"
            / "scripts"
            / "wechat_supervisor_tmux.sh"
        ).read_text(encoding="utf-8")
        wecom = (
            ROOT / "agentic_tools" / "wecom_agent" / "scripts" / "wecom_tmux.sh"
        ).read_text(encoding="utf-8")

        self.assertIn("start|ensure|stop", wechat)
        self.assertIn("ensure_runtime_windows", wechat)
        self.assertIn("window_id_by_name", wechat)
        self.assertIn("Started missing window", wechat)
        self.assertIn("reload-monitors", wechat)
        self.assertIn("reload_monitor_windows", wechat)
        self.assertIn("reload-unlock", wechat)
        self.assertIn("reload_unlock_watchdog", wechat)
        self.assertIn('UNLOCK_DRY_RUN="${WECHAT_UNLOCK_DRY_RUN:-0}"', wechat)
        self.assertIn('args+=(--dry-run)', wechat)
        self.assertIn('elif [[ -n "$UNLOCK_ADB_SERIAL" ]]', wechat)
        self.assertIn("wechat_transport_stall_guard.py", wecom)
        self.assertIn("--loop --repair", wecom)
        self.assertIn("--repair-agent", wecom)
        self.assertIn("window_exists health", wecom)
        self.assertIn("health-restart", wecom)
        self.assertIn("start_health_window", wecom)
        self.assertIn("gateway-restart", wecom)
        self.assertIn("start_gateway_window", wecom)
        self.assertIn("health_guard_reload_needed", wecom)
        self.assertIn("sha256sum \"$HEALTH_GUARD\"", wecom)
        self.assertIn("android_bridge_reload_needed", wecom)
        self.assertIn("sha256sum \"$ANDROID_BRIDGE\"", wecom)
        self.assertIn("kill_window_if_present", wecom)
        self.assertIn("external_required", wecom)
        self.assertIn("message_permission_unavailable", wecom)
        self.assertNotIn('tmux kill-window -t "$SESSION:external"', wecom)

        stack = (
            ROOT
            / "agentic_tools"
            / "wechat_gui_agent"
            / "scripts"
            / "wechat_stack_tmux.sh"
        ).read_text(encoding="utf-8")
        self.assertIn("echomind_language_scheduler_tmux.sh", stack)
        self.assertIn("start_echomind", stack)
        self.assertIn('CAREER_MODEL="${WECHAT_CAREER_AGENT_MODEL:-}"', stack)
        self.assertIn('CAREER_EFFORT="${WECHAT_CAREER_AGENT_EFFORT:-xhigh}"', stack)


if __name__ == "__main__":
    unittest.main()
