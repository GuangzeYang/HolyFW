#!/usr/bin/env python3
"""Tests for attacker batch generation, serial execution, and result logs."""

from __future__ import annotations

import json
import logging
import re
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

from common.agent_request_abc import AgentRequestError, AgentResponse

from attacker.logging_setup import write_request_task_md

from attacker.execute import MISSING_EXIT_CODE, execute_task, run_opencode
from attacker.generation import (
    build_generation_messages,
    fill_next_batch,
    filter_tasks_to_lab_nets,
    load_generation_resources,
    parse_generated_tasks,
    request_task_batch,
    task_targets_in_lab_nets,
)
from attacker.planner import (
    action_signature,
    executed_today,
    filter_planner_batch,
    parse_task_action,
    preferred_auth_credential,
    record_campaign_progress,
    SUPPORTED_TECHNIQUES,
)
from attacker.task_file import (
    all_completed,
    empty_slot_indices,
    load_attacker_payload,
    load_attacker_tasks,
    normalize_task_item,
    pending_ready,
    save_attacker_tasks,
    tasks_from_schedule,
)
from attacker.capture_paths import capture_file_stem, dataset_output_dir, resolve_attacker_skill_root
from attacker.runtime import reconcile_unsupported_tasks, run_loop, step


CATALOG_TECHNIQUE_IDS = (
    "discovery.orientation",
    "discovery.host-scan",
    "discovery.port-scan",
    "discovery.host-identify",
    "discovery.user-enum-kerbrute",
    "discovery.user-enum-ldap",
    "discovery.user-enum-sid",
    "discovery.share-enum",
    "discovery.group-enum",
    "discovery.password-policy",
    "discovery.trust-enum",
    "discovery.security-software",
    "discovery.local-groups",
    "discovery.bloodhound",
    "credential.password-spray",
    "credential.brute-user",
    "credential.brute-force",
    "credential.asrep-roast",
    "credential.kerberoast",
    "credential.dump-secrets",
    "credential.dcsync",
    "credential.gpp-password",
    "credential.lsass-dump",
    "credential.laps",
    "credential.ntds-dit",
    "credential.dpapi",
    "credential.cached-logon",
    "privesc.adcs-find",
    "privesc.adcs-esc1",
    "privesc.adcs-auth",
    "privesc.printerbug",
    "privesc.unconstrained-tgt",
    "privesc.localgroup-add",
    "privesc.always-install-elevated",
    "privesc.unquoted-service",
    "privesc.schtask-system",
    "privesc.ms14-068",
    "privesc.nopac",
    "privesc.certifried",
    "lateral.pth-psexec",
    "lateral.pth-wmiexec",
    "lateral.pth-smbexec",
    "lateral.overpass-the-hash",
    "lateral.exec-wmiexec",
    "lateral.exec-smbexec",
    "lateral.exec-psexec",
    "lateral.exec-dcomexec",
    "lateral.exec-atexec",
    "lateral.delegation-enum",
    "lateral.delegation-s4u",
    "lateral.pass-the-ticket",
    "lateral.tool-transfer",
    "lateral.exec-winrm",
    "lateral.exec-schtasks",
    "lateral.remote-query",
    "collection.share-download",
    "collection.remote-file-search",
    "collection.local-file-download",
    "collection.archive",
    "collection.sysvol",
    "collection.gpo-files",
    "collection.ldap-export",
    "collection.unattend",
    "collection.ps-history",
    "collection.dns-zone",
    "collection.remote-stage",
    "steal.smb",
    "steal.psexec",
    "steal.sftp",
    "exfil.smb",
    "exfil.chunked-smb",
    "exfil.http",
    "exfil.https",
    "exfil.ftp",
    "exfil.dns",
    "exfil.icmp",
    "exfil.bits",
    "exfil.winrm",
    "exfil.webdav",
)


def _now(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 8, 23, hour, minute, tzinfo=datetime.now().astimezone().tzinfo)


class ParseGeneratedTasksTests(unittest.TestCase):
    def test_tasks_object_and_raw_array(self) -> None:
        self.assertEqual(
            parse_generated_tasks('{"tasks": ["Use the ad-attack skill: execute discovery.orientation against domain."]}'),
            ["Use the ad-attack skill: execute discovery.orientation against domain."],
        )
        self.assertEqual(
            parse_generated_tasks('["alpha", {"task": "beta"}]'),
            ["alpha", "beta"],
        )

    def test_empty_response(self) -> None:
        self.assertEqual(parse_generated_tasks(""), [])
        self.assertEqual(parse_generated_tasks("not json"), [])


class TaskFileTests(unittest.TestCase):
    def test_schedule_creates_empty_content_slots(self) -> None:
        tasks = tasks_from_schedule(["09:11", "10:22"])
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[0]["planned_time"], "09:11")
        self.assertEqual(tasks[0]["task"], "")
        self.assertEqual(tasks[0]["started_at"], "")
        self.assertEqual(tasks[0]["completed_at"], "")
        self.assertRegex(tasks[0]["task_id"], r"^[0-9a-f]{16}$")

    def test_round_trip_list_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tasks_08-23.json"
            original = tasks_from_schedule(["09:11"])
            save_attacker_tasks(path, original)
            loaded = load_attacker_tasks(path)
        self.assertEqual(loaded[0]["planned_time"], "09:11")
        self.assertEqual(loaded[0]["task_id"], original[0]["task_id"])

    def test_normalize_keeps_execution_fields(self) -> None:
        item = normalize_task_item(
            {
                "task": "Use the ad-discovery skill: execute discovery.orientation against domain.",
                "planned_time": "09:11",
                "started_at": "",
                "completed_at": "2026-08-23T09:12:00",
                "exit_code": "0",
                "status": "success",
                "technique_id": "discovery.orientation",
                "action_signature": "discovery.orientation||domain|",
            }
        )
        self.assertEqual(item["status"], "success")
        self.assertEqual(item["exit_code"], "0")
        self.assertEqual(item["technique_id"], "discovery.orientation")
        self.assertEqual(item["action_signature"], "discovery.orientation||domain|")


class BatchFillTests(unittest.TestCase):
    def test_fills_five_then_remainder(self) -> None:
        tasks = tasks_from_schedule(["09:11", "09:22", "10:01", "14:07", "15:20", "16:33"])
        batches: list[int] = []

        def request_batch(*, batch_size: int, **_kwargs: object) -> list[str]:
            batches.append(batch_size)
            return [f"task-{index}" for index in range(batch_size)]

        fill_next_batch(
            tasks,
            batch_size=5,
            agent_client=mock.Mock(),
            request_batch=request_batch,
        )
        self.assertEqual(batches, [5])
        self.assertEqual(empty_slot_indices(tasks), [5])
        self.assertEqual(len(pending_ready(tasks)), 5)

        fill_next_batch(
            tasks,
            batch_size=5,
            agent_client=mock.Mock(),
            request_batch=request_batch,
        )
        self.assertEqual(batches, [5, 1])
        self.assertEqual(empty_slot_indices(tasks), [])
        self.assertEqual(tasks[5]["task"], "task-0")


class SchedulerStepTests(unittest.TestCase):
    def test_no_pending_triggers_fill(self) -> None:
        tasks = tasks_from_schedule(["09:11", "09:22"])
        fills: list[int] = []

        def fill(current: list[dict[str, str]], size: int) -> list[dict[str, str]]:
            fills.append(size)
            for item in current:
                if not item["task"]:
                    item["task"] = "generated"
                    break
            return current

        action = step(
            tasks,
            now=_now(8, 0),
            batch_size=5,
            fill_batch=fill,
            execute_one=lambda _item: None,
        )
        self.assertEqual(action, "filled")
        self.assertEqual(fills, [2])
        self.assertEqual(pending_ready(tasks)[0]["task"], "generated")

    def test_due_and_overdue_run_serially(self) -> None:
        tasks = tasks_from_schedule(["09:11", "09:22", "16:00"])
        tasks[0]["task"] = "one"
        tasks[1]["task"] = "two"
        tasks[2]["task"] = "later"
        order: list[str] = []

        def execute_one(item: dict[str, str]) -> None:
            order.append(item["task"])
            item["completed_at"] = "done"

        action = step(
            tasks,
            now=_now(12, 0),
            batch_size=5,
            fill_batch=lambda current, _size: current,
            execute_one=execute_one,
        )
        self.assertEqual(action, "executed")
        self.assertEqual(order, ["one", "two"])
        self.assertEqual(tasks[2]["completed_at"], "")

    def test_future_tasks_wait(self) -> None:
        tasks = tasks_from_schedule(["16:00"])
        tasks[0]["task"] = "later"
        executed = []
        action = step(
            tasks,
            now=_now(9, 0),
            batch_size=5,
            fill_batch=lambda current, _size: current,
            execute_one=lambda item: executed.append(item),
        )
        self.assertEqual(action, "wait")
        self.assertEqual(executed, [])

    def test_all_completed_is_done(self) -> None:
        tasks = tasks_from_schedule(["09:11"])
        tasks[0]["task"] = "one"
        tasks[0]["completed_at"] = "2026-08-23T09:12:00"
        self.assertTrue(all_completed(tasks))
        action = step(
            tasks,
            now=_now(18, 0),
            batch_size=5,
            fill_batch=lambda current, _size: current,
            execute_one=lambda _item: None,
        )
        self.assertEqual(action, "done")


class ExecutionLogTests(unittest.TestCase):
    def test_execute_task_writes_markdown_transcript(self) -> None:
        item = {
            "task": "Use the ad-discovery skill: execute discovery.orientation against domain.",
            "planned_time": "09:15",
            "started_at": "",
            "completed_at": "",
        }
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            execute_task(
                item,
                logs_dir=logs_dir,
                timeout_seconds=30,
                now=_now(9, 16),
                runner=lambda _task, _timeout: (0, "agent output"),
                day=datetime(2026, 8, 23).date(),
            )
            self.assertTrue(item["started_at"])
            self.assertTrue(item["completed_at"])
            self.assertEqual(item["status"], "success")
            self.assertEqual(item["exit_code"], "0")
            self.assertRegex(item["task_id"], r"^[0-9a-f]{16}$")
            path = logs_dir / "2026-08-23" / f"{item['task_id']}.md"
            self.assertTrue(path.is_file())
            text = path.read_text(encoding="utf-8")
            self.assertIn(item["task_id"], text)
            self.assertIn("agent output", text)
            self.assertIn("## Output", text)
            self.assertNotIn("## stdout", text)
            self.assertNotIn("## stderr", text)
            yaml_block = text.split("---", 2)[1]
            self.assertIn("completed_at:", yaml_block)
            self.assertIn(item["completed_at"], yaml_block)
            self.assertIn("task:", yaml_block)
            self.assertIn("discovery.orientation", yaml_block)
            for key in ("exit_code", "command"):
                self.assertNotIn(f"{key}:", yaml_block)
            self.assertNotIn("\\n", text.split("## Output", 1)[1])
            self.assertFalse(list(logs_dir.glob("*.jsonl")))
            self.assertFalse((path.with_suffix(".txt")).is_file())

    def test_execute_task_warns_when_filter_txt_missing(self) -> None:
        item = {
            "task": "Use the ad-discovery skill: execute discovery.orientation against domain.",
            "planned_time": "09:15",
            "started_at": "",
            "completed_at": "",
        }
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            with self.assertLogs("attacker.execute", level="WARNING") as logged:
                execute_task(
                    item,
                    logs_dir=logs_dir,
                    timeout_seconds=30,
                    now=_now(9, 16),
                    runner=lambda _task, _timeout: (0, "agent output"),
                    day=datetime(2026, 8, 23).date(),
                )
            self.assertTrue(any("Missing task display filter" in line for line in logged.output))

    def test_execute_task_completed_at_is_not_copied_from_now(self) -> None:
        item = {
            "task": "Use the ad-discovery skill: execute discovery.orientation against domain.",
            "planned_time": "09:15",
            "started_at": "",
            "completed_at": "",
        }
        with tempfile.TemporaryDirectory() as tmp:
            execute_task(
                item,
                logs_dir=Path(tmp),
                timeout_seconds=30,
                now=_now(9, 16),
                runner=lambda _task, _timeout: (0, "agent output"),
                day=datetime(2026, 8, 23).date(),
            )
            self.assertTrue(item["started_at"].startswith("2026-08-23T09:16:00"))
            self.assertNotEqual(item["started_at"], item["completed_at"])
            self.assertGreater(item["completed_at"], item["started_at"])

    def test_execute_task_merges_stderr_then_stdout(self) -> None:
        item = {
            "task": "Use the ad-discovery skill: execute discovery.orientation against domain.",
            "planned_time": "09:15",
            "started_at": "",
            "completed_at": "",
        }
        with tempfile.TemporaryDirectory() as tmp:
            execute_task(
                item,
                logs_dir=Path(tmp),
                timeout_seconds=30,
                now=_now(9, 16),
                runner=lambda _task, _timeout: (0, "final answer\n", "\x1b[0m→ Skill\n"),
                day=datetime(2026, 8, 23).date(),
            )
            path = Path(tmp) / "2026-08-23" / f"{item['task_id']}.md"
            text = path.read_text(encoding="utf-8")
            output = text.split("## Output", 1)[1]
            self.assertNotIn("\x1b", output)
            self.assertIn("→ Skill", output)
            self.assertIn("final answer", output)
            self.assertLess(output.find("Skill"), output.find("final answer"))

    def test_execute_task_renders_jsonl_thinking(self) -> None:
        item = {
            "task": "Use the ad-discovery skill: execute discovery.orientation against domain.",
            "planned_time": "09:15",
            "started_at": "",
            "completed_at": "",
        }
        jsonl = "\n".join(
            [
                '{"type": "reasoning", "part": {"text": "Scan the DC first."}}',
                '{"type": "tool_use", "part": {"tool": "skill", "state": {"status": "completed", "input": {"name": "ad-attack"}}}}',
                '{"type": "text", "part": {"text": "Host identified."}}',
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            execute_task(
                item,
                logs_dir=Path(tmp),
                timeout_seconds=30,
                now=_now(9, 16),
                runner=lambda _task, _timeout: (0, jsonl, ""),
                day=datetime(2026, 8, 23).date(),
            )
            path = Path(tmp) / "2026-08-23" / f"{item['task_id']}.md"
            output = path.read_text(encoding="utf-8").split("## Output", 1)[1]
            self.assertIn("Thinking:\nScan the DC first.", output)
            self.assertIn('→ Skill "ad-attack"', output)
            self.assertIn("Host identified.", output)
            self.assertLess(output.find("Thinking:"), output.find("Skill"))
            self.assertNotIn('"type": "reasoning"', output)


class CapturePathTests(unittest.TestCase):
    def test_env_dir_and_task_id_prefix_without_timestamp(self) -> None:
        env = {
            "HOLYFW_ATTACKER_TASK_ID": "abc123def4567890",
            "HOLYFW_ATTACKER_OUTPUT_DIR": r"C:\attacker\logs\2026-08-26",
        }
        self.assertEqual(
            dataset_output_dir(env=env, config_output_dir="output", skill_root=Path("skill")),
            Path(r"C:\attacker\logs\2026-08-26"),
        )
        self.assertEqual(
            capture_file_stem("pass-the-ticket", env=env),
            "abc123def4567890_pass-the-ticket",
        )
        self.assertEqual(
            capture_file_stem("pass-the-ticket", "Security", env=env),
            "abc123def4567890_pass-the-ticket_Security",
        )
        self.assertNotRegex(capture_file_stem("pass-the-ticket", env=env), r"\d{8}_\d{6}")

    def test_fallback_stem_has_no_date_suffix(self) -> None:
        self.assertEqual(capture_file_stem("discovery.host-identify", env={}), "discovery_host-identify")

    def test_resolve_attacker_skill_root_prefers_installed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installed = Path(tmp) / ".config" / "opencode" / "skills" / "ad-attack"
            installed.mkdir(parents=True)
            (installed / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            with mock.patch.object(Path, "home", return_value=Path(tmp)):
                self.assertEqual(resolve_attacker_skill_root(), installed)


class RunOpencodeCwdTests(unittest.TestCase):
    def test_run_opencode_sets_cwd_to_skill_root(self) -> None:
        skill = Path("/tmp/ad-attack-skill")
        completed = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch("attacker.execute.resolve_opencode_executable", return_value="opencode"):
            with mock.patch("attacker.execute.resolve_attacker_skill_root", return_value=skill):
                with mock.patch(
                    "attacker.execute.runtime_opencode_model_spec",
                    return_value="deepseek/deepseek-v4-flash",
                ):
                    with mock.patch("attacker.execute.subprocess.run", return_value=completed) as run:
                        code, _out, _err = run_opencode(
                            "Use the ad-discovery skill: execute discovery.orientation against domain.", 10
                        )
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs.get("cwd"), str(skill))
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--model") + 1], "deepseek/deepseek-v4-flash")

    def test_build_opencode_argv_uses_llm_json_enable(self) -> None:
        from common.llm_catalog import ProviderRecord
        from attacker.execute import build_opencode_argv

        record = ProviderRecord(
            name="zhipu",
            base_url="https://open.bigmodel.cn/api/paas/v4",
            models="GLM-4.7-Flash",
            env="ZHIPU_API_KEY",
            enable=True,
        )
        with (
            mock.patch("attacker.execute.resolve_opencode_executable", return_value="opencode"),
            mock.patch("attacker.execute.enabled_provider", return_value=("zhipu", record)),
        ):
            argv = build_opencode_argv("hi")
        self.assertEqual(argv[argv.index("--model") + 1], "zhipu/GLM-4.7-Flash")


class RunLoopTests(unittest.TestCase):
    def test_loop_fills_executes_and_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "config.json").write_text(
                json.dumps(
                    {
                        "batch_size": 5,
                        "poll_interval_seconds": 1,
                        "exec": {"timeout_seconds": 30},
                        "generator": {
                            "max_attempts": 1,
                            "time_model": {
                                "tasks_per_role": 3,
                                "mu_am_minutes": 630,
                                "mu_pm_minutes": 900,
                                "sigma_am_minutes": 50,
                                "sigma_pm_minutes": 65,
                                "a_am": 1.0,
                                "a_pm": 1.0,
                                "phi": 0.85,
                                "sigma_eta": 0.18,
                                "avoid_five_minutes": True,
                            },
                        },
                        "paths": {"data_dir": "role_task", "logs_dir": "logs"},
                    }
                ),
                encoding="utf-8",
            )
            fills: list[int] = []

            def fill(current: list[dict[str, str]], size: int) -> list[dict[str, str]]:
                fills.append(size)
                filled = 0
                for item in current:
                    if not item["task"] and filled < size:
                        item["task"] = f"generated-{filled}"
                        filled += 1
                return current

            def execute_one(item: dict[str, str]) -> None:
                item["started_at"] = "start"
                item["completed_at"] = "done"

            with mock.patch("attacker.runtime.resolve_workspace", return_value=workspace):
                with mock.patch(
                    "attacker.runtime.generate_schedule",
                    return_value=["09:11", "09:22", "10:03"],
                ):
                    code = run_loop(
                        config_path=workspace / "config.json",
                        day=datetime(2026, 8, 23).date(),
                        now_fn=lambda: _now(18, 0),
                        sleep_fn=lambda _seconds: None,
                        fill_batch=fill,
                        execute_one=execute_one,
                    )
            self.assertEqual(code, 0)
            self.assertEqual(fills, [3])
            stored = load_attacker_tasks(workspace / "role_task" / "tasks_08-23.json")
            self.assertTrue(all_completed(stored))
            self.assertEqual([item["task"] for item in stored], ["generated-0", "generated-1", "generated-2"])


class ContinuousRunLoopTests(unittest.TestCase):
    def test_rolls_over_to_next_day_without_exiting(self) -> None:
        tz = datetime.now().astimezone().tzinfo

        class _StopLoop(Exception):
            pass

        clock = {"now": datetime(2026, 8, 23, 18, 0, tzinfo=tz)}
        sleeps = {"n": 0}

        def now_fn() -> datetime:
            return clock["now"]

        def sleep_fn(_seconds: float) -> None:
            sleeps["n"] += 1
            if sleeps["n"] >= 2:
                raise _StopLoop()
            clock["now"] = datetime(2026, 8, 24, 18, 0, tzinfo=tz)

        fills: list[int] = []

        def fill(current: list[dict[str, str]], size: int) -> list[dict[str, str]]:
            fills.append(size)
            filled = 0
            for item in current:
                if not item["task"] and filled < size:
                    item["task"] = f"generated-{filled}"
                    filled += 1
            return current

        def execute_one(item: dict[str, str]) -> None:
            item["started_at"] = "start"
            item["completed_at"] = "done"

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "config.json").write_text(
                json.dumps(
                    {
                        "batch_size": 5,
                        "poll_interval_seconds": 1,
                        "exec": {"timeout_seconds": 30},
                        "generator": {
                            "max_attempts": 1,
                            "time_model": {
                                "tasks_per_role": 3,
                                "mu_am_minutes": 630,
                                "mu_pm_minutes": 900,
                                "sigma_am_minutes": 50,
                                "sigma_pm_minutes": 65,
                                "a_am": 1.0,
                                "a_pm": 1.0,
                                "phi": 0.85,
                                "sigma_eta": 0.18,
                                "avoid_five_minutes": True,
                            },
                        },
                        "paths": {"data_dir": "role_task", "logs_dir": "logs"},
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("attacker.runtime.resolve_workspace", return_value=workspace):
                with mock.patch(
                    "attacker.runtime.generate_schedule",
                    return_value=["09:11", "09:22", "10:03"],
                ):
                    with self.assertRaises(_StopLoop):
                        run_loop(
                            config_path=workspace / "config.json",
                            now_fn=now_fn,
                            sleep_fn=sleep_fn,
                            fill_batch=fill,
                            execute_one=execute_one,
                            run_forever=True,
                        )
            attacker_logger = logging.getLogger("attacker")
            for handler in list(attacker_logger.handlers):
                if getattr(handler, "name", None) == "attacker_dated_file":
                    attacker_logger.removeHandler(handler)
                    try:
                        handler.close()
                    except Exception:
                        pass
            self.assertEqual(fills, [3, 3])
            first_day = load_attacker_tasks(workspace / "role_task" / "tasks_08-23.json")
            second_day = load_attacker_tasks(workspace / "role_task" / "tasks_08-24.json")
            self.assertTrue(all_completed(first_day))
            self.assertTrue(all_completed(second_day))

    @staticmethod
    def _write_deferral_config(workspace: Path) -> None:
        (workspace / "config.json").write_text(
            json.dumps(
                {
                    "batch_size": 5,
                    "poll_interval_seconds": 1,
                    "exec": {"timeout_seconds": 30},
                    "generator": {
                        "max_attempts": 1,
                        "time_model": {
                            "tasks_per_role": 3,
                            "mu_am_minutes": 630,
                            "mu_pm_minutes": 900,
                            "sigma_am_minutes": 50,
                            "sigma_pm_minutes": 65,
                            "a_am": 1.0,
                            "a_pm": 1.0,
                            "phi": 0.85,
                            "sigma_eta": 0.18,
                            "avoid_five_minutes": True,
                        },
                    },
                    "paths": {"data_dir": "role_task", "logs_dir": "logs"},
                }
            ),
            encoding="utf-8",
        )

    def test_wait_next_day_skips_current_day_then_runs_next(self) -> None:
        tz = datetime.now().astimezone().tzinfo

        class _StopLoop(Exception):
            pass

        clock = {"now": datetime(2026, 8, 23, 18, 0, tzinfo=tz)}
        sleeps = {"n": 0}

        def now_fn() -> datetime:
            return clock["now"]

        def sleep_fn(_seconds: float) -> None:
            sleeps["n"] += 1
            if sleeps["n"] == 2:
                clock["now"] = datetime(2026, 8, 24, 18, 0, tzinfo=tz)
                return
            if sleeps["n"] >= 3:
                raise _StopLoop()

        fills: list[int] = []

        def fill(current: list[dict[str, str]], size: int) -> list[dict[str, str]]:
            fills.append(size)
            filled = 0
            for item in current:
                if not item["task"] and filled < size:
                    item["task"] = f"generated-{filled}"
                    filled += 1
            return current

        def execute_one(item: dict[str, str]) -> None:
            item["started_at"] = "start"
            item["completed_at"] = "done"

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            self._write_deferral_config(workspace)
            with mock.patch("attacker.runtime.resolve_workspace", return_value=workspace):
                with mock.patch(
                    "attacker.runtime.generate_schedule",
                    return_value=["09:11", "09:22", "10:03"],
                ):
                    with self.assertRaises(_StopLoop):
                        run_loop(
                            config_path=workspace / "config.json",
                            now_fn=now_fn,
                            sleep_fn=sleep_fn,
                            fill_batch=fill,
                            execute_one=execute_one,
                            run_forever=True,
                            wait_next_day=True,
                        )
            attacker_logger = logging.getLogger("attacker")
            for handler in list(attacker_logger.handlers):
                if getattr(handler, "name", None) == "attacker_dated_file":
                    attacker_logger.removeHandler(handler)
                    try:
                        handler.close()
                    except Exception:
                        pass
            self.assertEqual(fills, [3])
            self.assertFalse((workspace / "role_task" / "tasks_08-23.json").exists())
            next_day = load_attacker_tasks(workspace / "role_task" / "tasks_08-24.json")
            self.assertTrue(all_completed(next_day))

    def test_wait_next_day_with_once_runs_single_day_and_exits(self) -> None:
        tz = datetime.now().astimezone().tzinfo
        clock = {"now": datetime(2026, 8, 23, 18, 0, tzinfo=tz)}
        sleeps = {"n": 0}

        def now_fn() -> datetime:
            return clock["now"]

        def sleep_fn(_seconds: float) -> None:
            sleeps["n"] += 1
            if sleeps["n"] == 2:
                clock["now"] = datetime(2026, 8, 24, 18, 0, tzinfo=tz)

        def fill(current: list[dict[str, str]], size: int) -> list[dict[str, str]]:
            filled = 0
            for item in current:
                if not item["task"] and filled < size:
                    item["task"] = f"generated-{filled}"
                    filled += 1
            return current

        def execute_one(item: dict[str, str]) -> None:
            item["started_at"] = "start"
            item["completed_at"] = "done"

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            self._write_deferral_config(workspace)
            with mock.patch("attacker.runtime.resolve_workspace", return_value=workspace):
                with mock.patch(
                    "attacker.runtime.generate_schedule",
                    return_value=["09:11", "09:22", "10:03"],
                ):
                    code = run_loop(
                        config_path=workspace / "config.json",
                        now_fn=now_fn,
                        sleep_fn=sleep_fn,
                        fill_batch=fill,
                        execute_one=execute_one,
                        run_forever=False,
                        wait_next_day=True,
                    )
            attacker_logger = logging.getLogger("attacker")
            for handler in list(attacker_logger.handlers):
                if getattr(handler, "name", None) == "attacker_dated_file":
                    attacker_logger.removeHandler(handler)
                    try:
                        handler.close()
                    except Exception:
                        pass
            self.assertEqual(code, 0)
            self.assertFalse((workspace / "role_task" / "tasks_08-23.json").exists())
            next_day = load_attacker_tasks(workspace / "role_task" / "tasks_08-24.json")
            self.assertTrue(all_completed(next_day))

    def test_retries_failed_fill_in_continuous_mode(self) -> None:
        tz = datetime.now().astimezone().tzinfo

        class _StopLoop(Exception):
            pass

        clock = {"now": datetime(2026, 8, 23, 18, 0, tzinfo=tz)}
        sleeps = {"n": 0}
        fill_attempts = {"n": 0}

        def now_fn() -> datetime:
            return clock["now"]

        def sleep_fn(_seconds: float) -> None:
            sleeps["n"] += 1
            if sleeps["n"] >= 2:
                raise _StopLoop()

        def fill(current: list[dict[str, str]], size: int) -> list[dict[str, str]]:
            fill_attempts["n"] += 1
            if fill_attempts["n"] == 1:
                raise RuntimeError("simulated fill failure")
            filled = 0
            for item in current:
                if not item["task"] and filled < size:
                    item["task"] = f"generated-{filled}"
                    filled += 1
            return current

        def execute_one(item: dict[str, str]) -> None:
            item["started_at"] = "start"
            item["completed_at"] = "done"

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "config.json").write_text(
                json.dumps(
                    {
                        "batch_size": 5,
                        "poll_interval_seconds": 1,
                        "exec": {"timeout_seconds": 30},
                        "generator": {
                            "max_attempts": 1,
                            "generation_retry_interval_seconds": 5,
                            "time_model": {
                                "tasks_per_role": 3,
                                "mu_am_minutes": 630,
                                "mu_pm_minutes": 900,
                                "sigma_am_minutes": 50,
                                "sigma_pm_minutes": 65,
                                "a_am": 1.0,
                                "a_pm": 1.0,
                                "phi": 0.85,
                                "sigma_eta": 0.18,
                                "avoid_five_minutes": True,
                            },
                        },
                        "paths": {"data_dir": "role_task", "logs_dir": "logs"},
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("attacker.runtime.resolve_workspace", return_value=workspace):
                with mock.patch(
                    "attacker.runtime.generate_schedule",
                    return_value=["09:11", "09:22", "10:03"],
                ):
                    with self.assertLogs("attacker", level="INFO") as captured:
                        with self.assertRaises(_StopLoop):
                            run_loop(
                                config_path=workspace / "config.json",
                                now_fn=now_fn,
                                sleep_fn=sleep_fn,
                                fill_batch=fill,
                                execute_one=execute_one,
                                run_forever=True,
                            )
            text = "\n".join(captured.output)
            self.assertIn("Scheduler step failed", text)
            self.assertIn("retrying", text)
            self.assertEqual(fill_attempts["n"], 2)
            stored = load_attacker_tasks(workspace / "role_task" / "tasks_08-23.json")
            self.assertTrue(all_completed(stored))

    def test_continuous_done_wait_logs_once(self) -> None:
        tz = datetime.now().astimezone().tzinfo

        class _StopLoop(Exception):
            pass

        sleeps = {"n": 0}

        def now_fn() -> datetime:
            return datetime(2026, 8, 23, 18, 0, tzinfo=tz)

        def sleep_fn(_seconds: float) -> None:
            sleeps["n"] += 1
            if sleeps["n"] >= 2:
                raise _StopLoop()

        def fill(current: list[dict[str, str]], size: int) -> list[dict[str, str]]:
            filled = 0
            for item in current:
                if not item["task"] and filled < size:
                    item["task"] = f"generated-{filled}"
                    filled += 1
            return current

        def execute_one(item: dict[str, str]) -> None:
            item["started_at"] = "start"
            item["completed_at"] = "done"

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "config.json").write_text(
                json.dumps(
                    {
                        "batch_size": 5,
                        "poll_interval_seconds": 1,
                        "exec": {"timeout_seconds": 30},
                        "generator": {
                            "max_attempts": 1,
                            "time_model": {
                                "tasks_per_role": 3,
                                "mu_am_minutes": 630,
                                "mu_pm_minutes": 900,
                                "sigma_am_minutes": 50,
                                "sigma_pm_minutes": 65,
                                "a_am": 1.0,
                                "a_pm": 1.0,
                                "phi": 0.85,
                                "sigma_eta": 0.18,
                                "avoid_five_minutes": True,
                            },
                        },
                        "paths": {"data_dir": "role_task", "logs_dir": "logs"},
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("attacker.runtime.resolve_workspace", return_value=workspace):
                with mock.patch(
                    "attacker.runtime.generate_schedule",
                    return_value=["09:11", "09:22", "10:03"],
                ):
                    with self.assertLogs("attacker", level="INFO") as captured:
                        with self.assertRaises(_StopLoop):
                            run_loop(
                                config_path=workspace / "config.json",
                                now_fn=now_fn,
                                sleep_fn=sleep_fn,
                                fill_batch=fill,
                                execute_one=execute_one,
                                run_forever=True,
                            )
            silent_lines = [
                line
                for line in captured.output
                if "waiting silently for the next active task day" in line
            ]
            self.assertEqual(len(silent_lines), 1)
            stored = load_attacker_tasks(workspace / "role_task" / "tasks_08-23.json")
            self.assertTrue(all_completed(stored))


class SchedulerLogTests(unittest.TestCase):
    def test_run_loop_logs_fill_wait_execute_done(self) -> None:
        tz = datetime.now().astimezone().tzinfo
        clock = {"now": datetime(2026, 8, 23, 8, 0, tzinfo=tz)}
        sleeps = {"n": 0}

        def now_fn() -> datetime:
            return clock["now"]

        def sleep_fn(_seconds: float) -> None:
            sleeps["n"] += 1
            if sleeps["n"] >= 2:
                clock["now"] = datetime(2026, 8, 23, 19, 0, tzinfo=tz)

        def fill(current: list[dict[str, str]], size: int) -> list[dict[str, str]]:
            filled = 0
            for item in current:
                if not item["task"] and filled < size:
                    item["task"] = f"generated-{filled}"
                    filled += 1
            return current

        def execute_one(item: dict[str, str]) -> None:
            item["started_at"] = "start"
            item["completed_at"] = "done"

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "config.json").write_text(
                json.dumps(
                    {
                        "batch_size": 5,
                        "poll_interval_seconds": 15,
                        "exec": {"timeout_seconds": 30},
                        "generator": {
                            "max_attempts": 1,
                            "time_model": {
                                "tasks_per_role": 1,
                                "mu_am_minutes": 630,
                                "mu_pm_minutes": 900,
                                "sigma_am_minutes": 50,
                                "sigma_pm_minutes": 65,
                                "a_am": 1.0,
                                "a_pm": 1.0,
                                "phi": 0.85,
                                "sigma_eta": 0.18,
                                "avoid_five_minutes": True,
                            },
                        },
                        "paths": {"data_dir": "role_task", "logs_dir": "logs"},
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("attacker.runtime.resolve_workspace", return_value=workspace):
                with mock.patch("attacker.runtime.generate_schedule", return_value=["18:11"]):
                    with self.assertLogs("attacker", level="INFO") as captured:
                        code = run_loop(
                            config_path=workspace / "config.json",
                            day=datetime(2026, 8, 23).date(),
                            now_fn=now_fn,
                            sleep_fn=sleep_fn,
                            fill_batch=fill,
                            execute_one=execute_one,
                        )
        self.assertEqual(code, 0)
        text = "\n".join(captured.output)
        self.assertIn("Filling next batch", text)
        self.assertIn("Waiting until planned_time=18:11", text)
        self.assertEqual(text.count("Waiting until planned_time=18:11"), 1)
        self.assertIn("Executing due task planned_time=18:11", text)
        self.assertIn("All attacker tasks completed", text)


class BaseTimeTests(unittest.TestCase):
    def test_shift_rewrites_planned_time_and_stamps_file(self) -> None:
        from datetime import date

        from common.schedule_shift import SCHEDULE_SHIFT_KEY

        from attacker.runtime import apply_attacker_base_time

        tasks = tasks_from_schedule(["09:06", "13:03", "17:46"])
        shifted, stamp, changed = apply_attacker_base_time(
            tasks,
            base_time=21,
            file_day=date(2026, 8, 21),
        )
        self.assertTrue(changed)
        self.assertEqual([item["planned_time"] for item in shifted], ["21:06", "01:03", "05:46"])
        assert stamp is not None
        self.assertEqual(stamp["base_time"], 21)
        self.assertEqual(stamp["origin_hour"], 9)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tasks_08-21.json"
            save_attacker_tasks(path, shifted, shift=stamp)
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload[SCHEDULE_SHIFT_KEY]["base_time"], 21)
            loaded, loaded_stamp = load_attacker_payload(path)
            self.assertEqual(loaded[0]["planned_time"], "21:06")
            assert loaded_stamp is not None
            self.assertEqual(loaded_stamp["base_time"], 21)

    def test_wrapped_midnight_task_is_not_due_before_next_day(self) -> None:
        from datetime import date

        from attacker.runtime import due_ready

        tasks = tasks_from_schedule(["21:06", "01:03"])
        tasks[0]["task"] = "evening"
        tasks[1]["task"] = "after-midnight"
        file_day = date(2026, 8, 21)
        evening_due = due_ready(tasks, datetime(2026, 8, 21, 22, 0), file_day=file_day)
        self.assertEqual([item["task"] for item in evening_due], ["evening"])
        morning_due = due_ready(tasks, datetime(2026, 8, 22, 1, 10), file_day=file_day)
        self.assertEqual([item["task"] for item in morning_due], ["evening", "after-midnight"])

    def test_cli_base_time_forwards_and_rejects_24(self) -> None:
        import attacker.cli as attacker_cli

        parser = attacker_cli.build_parser()
        args = parser.parse_args(["--base-time", "21"])
        self.assertEqual(args.base_time, 21)
        args = parser.parse_args(["run", "--base-time", "21"])
        self.assertEqual(args.base_time, 21)
        args = parser.parse_args(["--base-time", "21", "run"])
        self.assertEqual(args.base_time, 21)
        with self.assertRaises(SystemExit):
            parser.parse_args(["--base-time", "24"])

    def test_existing_list_file_is_restamped(self) -> None:
        from datetime import date

        from attacker.runtime import ensure_task_file

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tasks_08-21.json"
            save_attacker_tasks(path, tasks_from_schedule(["09:06", "13:03"]))
            tasks, stamp = ensure_task_file(
                path,
                expected_count=2,
                day=date(2026, 8, 21),
                time_model={"tasks_per_role": 2},
                base_time=21,
            )
            self.assertEqual([item["planned_time"] for item in tasks], ["21:06", "01:03"])
            assert stamp is not None
            self.assertEqual(stamp["base_time"], 21)
            loaded, loaded_stamp = load_attacker_payload(path)
            self.assertEqual([item["planned_time"] for item in loaded], ["21:06", "01:03"])
            assert loaded_stamp is not None
            self.assertEqual(loaded_stamp["base_time"], 21)

    def test_resolve_run_day_pins_yesterday_while_window_open(self) -> None:
        from datetime import date

        from attacker.runtime import resolve_run_day

        yesterday = date(2026, 8, 21)
        tasks = tasks_from_schedule(["21:06", "01:03"])
        stamp = {"origin_hour": 9, "base_time": 21, "file_day": yesterday.isoformat()}
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            save_attacker_tasks(data_dir / "tasks_08-21.json", tasks, shift=stamp)
            self.assertEqual(
                resolve_run_day(
                    data_dir,
                    now=datetime(2026, 8, 22, 1, 0),
                ),
                yesterday,
            )
            self.assertEqual(
                resolve_run_day(
                    data_dir,
                    now=datetime(2026, 8, 22, 6, 0),
                ),
                date(2026, 8, 22),
            )

    def test_loop_applies_cli_base_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "config.json").write_text(
                json.dumps(
                    {
                        "batch_size": 5,
                        "poll_interval_seconds": 1,
                        "base_time": 9,
                        "exec": {"timeout_seconds": 30},
                        "generator": {
                            "max_attempts": 1,
                            "time_model": {
                                "tasks_per_role": 3,
                                "mu_am_minutes": 630,
                                "mu_pm_minutes": 900,
                                "sigma_am_minutes": 50,
                                "sigma_pm_minutes": 65,
                                "a_am": 1.0,
                                "a_pm": 1.0,
                                "phi": 0.85,
                                "sigma_eta": 0.18,
                                "avoid_five_minutes": True,
                            },
                        },
                        "paths": {"data_dir": "role_task", "logs_dir": "logs"},
                    }
                ),
                encoding="utf-8",
            )

            def fill(current: list[dict[str, str]], size: int) -> list[dict[str, str]]:
                filled = 0
                for item in current:
                    if not item["task"] and filled < size:
                        item["task"] = f"generated-{filled}"
                        filled += 1
                return current

            def execute_one(item: dict[str, str]) -> None:
                item["started_at"] = "start"
                item["completed_at"] = "done"

            with mock.patch("attacker.runtime.resolve_workspace", return_value=workspace):
                with mock.patch(
                    "attacker.runtime.generate_schedule",
                    return_value=["09:11", "09:22", "10:03"],
                ):
                    code = run_loop(
                        config_path=workspace / "config.json",
                        day=datetime(2026, 8, 23).date(),
                        now_fn=lambda: _now(23, 0),
                        sleep_fn=lambda _seconds: None,
                        fill_batch=fill,
                        execute_one=execute_one,
                        base_time=21,
                    )
            self.assertEqual(code, 0)
            stored, stamp = load_attacker_payload(workspace / "role_task" / "tasks_08-23.json")
            self.assertEqual(
                [item["planned_time"] for item in stored],
                ["21:11", "21:22", "22:03"],
            )
            assert stamp is not None
            self.assertEqual(stamp["base_time"], 21)
            self.assertTrue(all_completed(stored))


class AttackerCliContinuousTests(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, mock.Mock]:
        import attacker.cli as attacker_cli

        with (
            mock.patch("attacker.cli.run_loop", return_value=0) as run,
            mock.patch("attacker.cli.configure_attacker_logging", return_value=Path("attacker.log")),
        ):
            code = attacker_cli.main(argv)
        return code, run

    def test_bare_run_is_continuous(self) -> None:
        code, run = self._run_cli([])
        self.assertEqual(code, 0)
        self.assertTrue(run.call_args.kwargs["run_forever"])

    def test_run_default_is_continuous(self) -> None:
        code, run = self._run_cli(["run"])
        self.assertEqual(code, 0)
        self.assertTrue(run.call_args.kwargs["run_forever"])

    def test_forever_flag_is_continuous(self) -> None:
        code, run = self._run_cli(["run", "--forever"])
        self.assertEqual(code, 0)
        self.assertTrue(run.call_args.kwargs["run_forever"])

    def test_once_runs_single_day(self) -> None:
        code, run = self._run_cli(["run", "--once"])
        self.assertEqual(code, 0)
        self.assertFalse(run.call_args.kwargs["run_forever"])

    def test_date_implies_single_day(self) -> None:
        code, run = self._run_cli(["run", "--date", "2026-08-23"])
        self.assertEqual(code, 0)
        self.assertFalse(run.call_args.kwargs["run_forever"])
        self.assertEqual(str(run.call_args.kwargs["day"]), "2026-08-23")

    def test_forever_and_once_conflict(self) -> None:
        import attacker.cli as attacker_cli

        with self.assertRaises(SystemExit):
            attacker_cli.main(["run", "--forever", "--once"])

    def test_forever_and_date_conflict(self) -> None:
        import attacker.cli as attacker_cli

        with self.assertRaises(SystemExit):
            attacker_cli.main(["run", "--forever", "--date", "2026-08-23"])


class GenerationMessageTests(unittest.TestCase):
    def test_fill_uses_model_client_payload(self) -> None:
        tasks = tasks_from_schedule(["09:11"])
        client = mock.Mock()
        client.request_completion.return_value = AgentResponse(
            model="test",
            response_text='{"tasks": ["Use the ad-attack skill: execute discovery.orientation against domain."]}',
            status_code=200,
            elapsed_seconds=0.1,
            raw_response_text="{}",
        )
        fill_next_batch(
            tasks,
            batch_size=5,
            agent_client=client,
            system_prompt="You are an automated planner",
            prompt_template="Use the ad-attack skill",
            state={"domain": {"name": "ndrtest.local"}},
            max_attempts=1,
        )
        self.assertIn("ad-attack skill", tasks[0]["task"])
        _args, kwargs = client.request_completion.call_args
        messages = kwargs["messages"]
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("automated planner", messages[0]["content"])
        user_payload = json.loads(messages[1]["content"])
        self.assertEqual(user_payload["prompt_template"], "Use the ad-attack skill")
        self.assertEqual(user_payload["state"]["domain"]["name"], "ndrtest.local")
        self.assertEqual(user_payload["lab_nets"], ["172.16.24.0/24"])
        self.assertIn("lab_nets", user_payload["output"])
        self.assertNotIn("known_completed_tasks", user_payload)
        self.assertIn("recent_actions", user_payload)
        self.assertIn("executed_today", user_payload)
        self.assertEqual(user_payload["executed_today"], [])
        self.assertTrue(user_payload["batch_constraints"]["opening_probe"])
        self.assertIn("username enumeration", user_payload["output"])
        self.assertIn("cooldowns", user_payload)
        self.assertIn("batch_constraints", user_payload)
        self.assertIn(user_payload["campaign"]["stage"], {"orientation", "enumeration", "collection"})

    def test_payload_caps_history_at_five_batches_and_prefers_admin_credential(self) -> None:
        now = datetime(2026, 8, 23, 11, 0)
        tasks = [
            {
                "task": f"completed-task-{i}",
                "completed_at": f"2026-08-23T{9 + (i // 6):02d}:{(i % 6) * 9:02d}:00",
                "status": "success",
                "planned_time": "09:00",
                "started_at": "2026-08-23T09:00:00",
                "task_id": f"{i:016d}",
            }
            for i in range(18)
        ]
        state = _foothold_state()
        state["users"] = [
            {"username": "alice", "password": "secret"},
            {"username": "Administrator", "password": "admin-secret", "is_domain_admin": True},
        ]
        _system, user_text = build_generation_messages(
            batch_size=3,
            tasks=tasks,
            system_prompt="system",
            prompt_template="template",
            state=state,
            lab_nets=("172.16.24.0/24",),
            now=now,
        )
        payload = json.loads(user_text)
        self.assertEqual(len(payload["executed_today"]), 15)
        self.assertEqual(len(payload["recent_actions"]), 15)
        self.assertEqual(payload["executed_today"][0]["task"], "completed-task-3")
        self.assertEqual(payload["executed_today"][-1]["task"], "completed-task-17")
        self.assertEqual(payload["preferred_auth"]["username"], "Administrator")
        self.assertEqual(payload["preferred_auth"]["field"], "password")
        self.assertEqual(payload["accepted_tasks"], [])
        self.assertFalse(payload["batch_constraints"]["opening_probe"])

    def test_payload_includes_fqdn_failures_and_failure_reason(self) -> None:
        state = _foothold_state()
        state["domain"]["dc_fqdn"] = "i1-dc1-c01.ndrtest.local"
        state["hosts"] = [
            {"ip": "172.16.24.11", "fqdn": "i1-dc1-c01.ndrtest.local", "role": "dc", "open_ports": [445]},
            {"ip": "172.16.24.34", "fqdn": "i1-pc4-c10.ndrtest.local", "role": "member", "open_ports": [445]},
        ]
        now = datetime(2026, 8, 23, 11, 0)
        dc_task = (
            r"Use the ad-steal skill: using the password of user alice, execute steal.smb "
            r"against host i1-dc1-c01.ndrtest.local "
            r"path \\i1-dc1-c01.ndrtest.local\Company_Data\HR-Private."
        )
        member_task = (
            "Use the ad-lateral skill: using the password of user alice, "
            "execute lateral.exec-wmiexec against host i1-pc4-c10.ndrtest.local."
        )
        tasks = [
            {
                "task": dc_task,
                "completed_at": "2026-08-23T09:10:00",
                "status": "failed",
                "technique_id": "steal.smb",
                "failure_reason": "DNS resolution failed for host",
                "planned_time": "09:00",
                "started_at": "2026-08-23T09:00:00",
                "task_id": "e" * 16,
            },
            {
                "task": member_task,
                "completed_at": "2026-08-23T09:20:00",
                "status": "failed",
                "technique_id": "lateral.exec-wmiexec",
                "failure_reason": "Access is denied",
                "planned_time": "09:00",
                "started_at": "2026-08-23T09:00:00",
                "task_id": "f" * 16,
            },
        ]
        _system, user_text = build_generation_messages(
            batch_size=3,
            tasks=tasks,
            system_prompt="system",
            prompt_template="template",
            state=state,
            lab_nets=("172.16.24.0/24",),
            now=now,
        )
        payload = json.loads(user_text)
        self.assertEqual(len(payload["fqdn_failures"]), 1)
        failure = payload["fqdn_failures"][0]
        self.assertEqual(failure["fqdn"], "i1-dc1-c01.ndrtest.local")
        self.assertEqual(failure["ip"], "172.16.24.11")
        self.assertEqual(failure["technique"], "steal.smb")
        self.assertIn("DNS", failure["failure_reason"])
        self.assertEqual(payload["executed_today"][0]["failure_reason"], "DNS resolution failed for host")
        self.assertTrue(
            any(row.get("failure_reason") == "Access is denied" for row in payload["recent_actions"])
        )
        self.assertIn("fqdn_failures", payload["output"])
        self.assertIn("domain.dc_fqdn", payload["output"])

    def test_generation_prompts_prefer_fqdn(self) -> None:
        system_prompt, prompt_template, _state = load_generation_resources()
        self.assertIn("domain.dc_fqdn", system_prompt)
        self.assertIn("fqdn_failures", system_prompt)
        self.assertIn("domain.dc_fqdn", prompt_template)
        self.assertIn("fqdn_failures", prompt_template)
        self.assertIn("i1-dc1-c01.ndrtest.local", prompt_template)
        self.assertIn("i1-pc4-c10.ndrtest.local", prompt_template)

    def test_rejects_host_outside_configured_lab_net(self) -> None:
        lab = ("172.16.24.0/24",)
        outside = "Use the ad-attack skill: execute discovery.port-scan against host 192.168.14.71."
        inside = "Use the ad-attack skill: execute discovery.port-scan against host 172.16.24.11."
        domain = "Use the ad-attack skill: execute discovery.orientation against domain."
        self.assertFalse(task_targets_in_lab_nets(outside, lab))
        self.assertTrue(task_targets_in_lab_nets(inside, lab))
        self.assertTrue(task_targets_in_lab_nets(domain, lab))
        self.assertFalse(
            task_targets_in_lab_nets(
                "Use the ad-attack skill: execute discovery.host-scan against subnet 192.168.14.0/24.",
                lab,
            )
        )
        self.assertTrue(
            task_targets_in_lab_nets(
                "Use the ad-attack skill: execute discovery.host-scan against subnet 172.16.24.0/24.",
                lab,
            )
        )
        self.assertEqual(filter_tasks_to_lab_nets([outside, inside, domain], lab), [inside, domain])
        self.assertTrue(
            task_targets_in_lab_nets(
                "Use the ad-attack skill: execute discovery.share-enum against host i1-dc1-c01.ndrtest.local.",
                lab,
                state={"domain": {"dc_ip": "172.16.24.11", "dc_fqdn": "i1-dc1-c01.ndrtest.local"}},
            )
        )

    def test_fill_retries_when_model_copies_example_lab(self) -> None:
        tasks = tasks_from_schedule(["09:11"])
        client = mock.Mock()
        client.request_completion.side_effect = [
            AgentResponse(
                model="test",
                response_text='{"tasks": ["Use the ad-attack skill: execute discovery.port-scan against host 192.168.14.71."]}',
                status_code=200,
                elapsed_seconds=0.1,
                raw_response_text="{}",
            ),
            AgentResponse(
                model="test",
                response_text='{"tasks": ["Use the ad-attack skill: execute discovery.port-scan against host 172.16.24.11."]}',
                status_code=200,
                elapsed_seconds=0.1,
                raw_response_text="{}",
            ),
        ]
        fill_next_batch(
            tasks,
            batch_size=1,
            agent_client=client,
            system_prompt="You are an automated planner",
            prompt_template="Use the ad-attack skill",
            state={"domain": {"dc_ip": "172.16.24.11"}},
            max_attempts=2,
            lab_nets=["172.16.24.0/24"],
        )
        self.assertIn("172.16.24.11", tasks[0]["task"])
        self.assertNotIn("192.168.14.71", tasks[0]["task"])
        self.assertEqual(client.request_completion.call_count, 2)

    def test_load_generation_resources_from_skill_pack(self) -> None:
        system_prompt, prompt_template, state = load_generation_resources()
        self.assertIn("automated planner", system_prompt.lower())
        self.assertIn("ad-attack", prompt_template)
        self.assertIn("ad-discovery", prompt_template)
        self.assertIn("ad-credential", prompt_template)
        self.assertIn("ad-privesc", prompt_template)
        self.assertIn("ad-exfil", prompt_template)
        self.assertIn("ad-steal", prompt_template)
        self.assertIsInstance(state, dict)
        self.assertIn("| id | requires | does | writes |", prompt_template)
        self.assertIn("requires", system_prompt)
        self.assertIn("Hard mutation constraints", system_prompt)
        self.assertIn("Campaign goal", system_prompt)
        self.assertIn("batch_constraints", system_prompt)
        self.assertIn("executed_today", system_prompt)
        self.assertIn("opening_probe", system_prompt)
        self.assertIn("lateral.exec-wmiexec", system_prompt)
        self.assertIn("steal.smb", system_prompt)
        self.assertIn("role_private_files", system_prompt)
        self.assertIn("Company_Data", system_prompt)
        self.assertIn("file server refuses", system_prompt)
        self.assertNotIn("Irregularly refresh", system_prompt)
        self.assertIn("share", system_prompt)
        self.assertIn("lab_nets", system_prompt)
        self.assertIn("172.16.24.0/24", prompt_template)
        self.assertNotIn("192.168.14.71", prompt_template)
        self.assertIn("Opening probe", prompt_template)
        self.assertIn("Remote shell", prompt_template)
        self.assertIn("`steal.smb`", prompt_template)
        self.assertIn("collection.share-download", prompt_template)
        self.assertIn("`collection.remote-file-search`", prompt_template)
        self.assertIn("`collection.local-file-download`", prompt_template)
        self.assertIn("`lateral.remote-query`", prompt_template)
        self.assertNotRegex(prompt_template, r"`collection\.local-file`")
        self.assertEqual(set(CATALOG_TECHNIQUE_IDS), SUPPORTED_TECHNIQUES)
        catalog_section = prompt_template.split("## 3. Technique ids", 1)[1].split("## 4.", 1)[0]
        catalog_rows = set(re.findall(r"^\| `([a-z0-9.-]+)` \|", catalog_section, re.MULTILINE))
        self.assertEqual(catalog_rows, SUPPORTED_TECHNIQUES)
        for technique_id in CATALOG_TECHNIQUE_IDS:
            self.assertIn(f"`{technique_id}`", prompt_template)


class IncrementalBatchFillTests(unittest.TestCase):
    _T1 = "Use the ad-lateral skill: using the password of user alice, execute lateral.exec-wmiexec against host 172.16.24.21."
    _T2 = "Use the ad-lateral skill: using the password of user alice, execute lateral.remote-query against host 172.16.24.21 query systeminfo."
    _T3 = "Use the ad-lateral skill: using the password of user alice, execute lateral.remote-query against host 172.16.24.21 query whoami."
    _T4 = "Use the ad-lateral skill: using the password of user alice, execute lateral.remote-query against host 172.16.24.21 query ipconfig."
    _DCSYNC = "Use the ad-credential skill: using the password of user alice, execute credential.dcsync against domain."
    _KERB = "Use the ad-credential skill: using the password of user alice, execute credential.kerberoast against domain."

    @staticmethod
    def _completed_tasks() -> list[dict[str, str]]:
        return [
            {
                "task": "Use the ad-discovery skill: execute discovery.orientation against domain.",
                "completed_at": "2026-08-23T09:00:00",
                "status": "success",
                "planned_time": "09:00",
                "started_at": "2026-08-23T09:00:00",
                "task_id": "c" * 16,
            }
        ]

    @staticmethod
    def _response(*texts: str) -> AgentResponse:
        return AgentResponse(
            model="test",
            response_text=json.dumps({"tasks": list(texts)}),
            status_code=200,
            elapsed_seconds=0.1,
            raw_response_text="{}",
        )

    def test_supplement_keeps_valid_tasks_and_requests_only_missing(self) -> None:
        client = mock.Mock()
        client.request_completion.side_effect = [
            self._response(self._T1, self._T2, self._T2),
            self._response(self._T3),
        ]
        result = request_task_batch(
            batch_size=3,
            tasks=self._completed_tasks(),
            agent_client=client,
            system_prompt="system",
            prompt_template="template",
            state=_foothold_state(),
            max_attempts=3,
            lab_nets=("172.16.24.0/24",),
            now=datetime(2026, 8, 23, 11, 0),
        )
        self.assertEqual(result, [self._T1, self._T2, self._T3])
        self.assertEqual(client.request_completion.call_count, 2)
        second_payload = json.loads(client.request_completion.call_args_list[1].args[0])
        self.assertEqual(second_payload["batch_size"], 1)
        self.assertEqual(second_payload["accepted_tasks"], [self._T1, self._T2])
        self.assertEqual(second_payload["batch_constraints"]["min_collection_or_lateral"], 2)

    def test_supplement_survives_transient_llm_error(self) -> None:
        client = mock.Mock()
        client.request_completion.side_effect = [
            self._response(self._T1, self._T2, self._T2),
            AgentRequestError("LLM API (xlc-proxy) returned HTTP 503", status_code=503),
            self._response(self._T3),
        ]
        result = request_task_batch(
            batch_size=3,
            tasks=self._completed_tasks(),
            agent_client=client,
            system_prompt="system",
            prompt_template="template",
            state=_foothold_state(),
            max_attempts=3,
            lab_nets=("172.16.24.0/24",),
            now=datetime(2026, 8, 23, 11, 0),
        )
        self.assertEqual(result, [self._T1, self._T2, self._T3])
        self.assertEqual(client.request_completion.call_count, 3)
        third_payload = json.loads(client.request_completion.call_args_list[2].args[0])
        self.assertEqual(third_payload["batch_size"], 1)
        self.assertEqual(third_payload["accepted_tasks"], [self._T1, self._T2])

    def test_full_batch_with_quota_shortfall_keeps_contributors_and_refills(self) -> None:
        client = mock.Mock()
        client.request_completion.side_effect = [
            self._response(self._T1, self._DCSYNC, self._KERB),
            self._response(self._T3, self._T4),
        ]
        result = request_task_batch(
            batch_size=3,
            tasks=self._completed_tasks(),
            agent_client=client,
            system_prompt="system",
            prompt_template="template",
            state=_foothold_state(),
            max_attempts=3,
            lab_nets=("172.16.24.0/24",),
            now=datetime(2026, 8, 23, 11, 0),
        )
        self.assertEqual(result, [self._T1, self._T3, self._T4])
        self.assertEqual(client.request_completion.call_count, 2)
        second_payload = json.loads(client.request_completion.call_args_list[1].args[0])
        self.assertEqual(second_payload["batch_size"], 2)
        self.assertEqual(second_payload["accepted_tasks"], [self._T1])

    def test_filter_quota_counts_accepted_tasks(self) -> None:
        kept, _reasons, quota_met = filter_planner_batch(
            [self._DCSYNC],
            state=_foothold_state(),
            tasks=self._completed_tasks(),
            batch_size=3,
            now=datetime(2026, 8, 23, 11, 0),
            accepted=[self._T1, self._T2],
        )
        self.assertEqual(kept, [self._DCSYNC])
        self.assertTrue(quota_met)

    def test_filter_rejects_duplicates_and_technique_cap_across_accepted(self) -> None:
        state = _foothold_state()
        tasks = self._completed_tasks()
        now = datetime(2026, 8, 23, 11, 0)
        duplicate, reasons, _quota = filter_planner_batch(
            [self._T1],
            state=state,
            tasks=tasks,
            batch_size=3,
            now=now,
            accepted=[self._T1, self._T2],
        )
        self.assertEqual(duplicate, [])
        self.assertTrue(any(reason.startswith("duplicate signature") for reason in reasons))
        capped, cap_reasons, _quota = filter_planner_batch(
            [self._T4],
            state=state,
            tasks=tasks,
            batch_size=3,
            now=now,
            accepted=[self._T2, self._T3],
        )
        self.assertEqual(capped, [])
        self.assertTrue(any(reason.startswith("technique cap:") for reason in cap_reasons))


class RequestTaskMdTests(unittest.TestCase):
    def _client(self, response: AgentResponse | Exception) -> mock.Mock:
        client = mock.Mock()
        client.provider_name = "xlc-proxy"
        client.model = "deepseek-v4-pro"
        client.api_base_url = "https://svip.xty.app/v1/chat/completions"
        if isinstance(response, Exception):
            client.request_completion.side_effect = response
        else:
            client.request_completion.return_value = response
        return client

    def test_write_request_task_md_uses_time_and_batch_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            clock = datetime(2026, 9, 10, 16, 56, 50, tzinfo=timezone.utc)
            path = write_request_task_md(
                logs_dir,
                day=date(2026, 9, 10),
                batch=1,
                attempt=2,
                provider="xlc-proxy",
                model="deepseek-v4-pro",
                base_url="https://svip.xty.app/v1/chat/completions",
                status_code=200,
                finish_reason="stop",
                messages=[
                    {"role": "system", "content": "planner"},
                    {"role": "user", "content": "fill five"},
                ],
                response_text="task text",
                raw_response_text='{"tasks":["task text"]}',
                request_state="finished",
                now=clock,
            )
            self.assertEqual(path.name, "165650_1.md")
            self.assertEqual(path.parent.name, "request_task_LLM_2026-09-10")
            content = path.read_text(encoding="utf-8")
            self.assertIn("batch: 1", content)
            self.assertIn("attempt: 2", content)
            self.assertIn("--- REQUEST ---", content)
            self.assertIn("role: system", content)
            self.assertIn("planner", content)
            self.assertIn("fill five", content)
            self.assertIn("--- RESPONSE_TEXT ---", content)
            self.assertIn("task text", content)
            collision = write_request_task_md(
                logs_dir,
                day=date(2026, 9, 10),
                batch=1,
                attempt=3,
                request_state="failed",
                now=clock,
            )
            self.assertEqual(collision.name, "165650_1_2.md")

    def test_fill_writes_success_md(self) -> None:
        tasks = tasks_from_schedule(["09:11"])
        client = self._client(
            AgentResponse(
                model="deepseek-v4-pro",
                response_text='{"tasks": ["Use the ad-attack skill: execute discovery.orientation against domain."]}',
                status_code=200,
                elapsed_seconds=0.1,
                raw_response_text='{"choices":[{"message":{"content":"ok"}}]}',
                finish_reason="stop",
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            fill_next_batch(
                tasks,
                batch_size=5,
                agent_client=client,
                system_prompt="You are an automated planner",
                prompt_template="Use the ad-attack skill",
                state={"domain": {"name": "ndrtest.local"}},
                max_attempts=1,
                logs_dir=logs_dir,
                day=date(2026, 9, 10),
            )
            files = list((logs_dir / "request_task_LLM_2026-09-10").glob("*_1.md"))
            self.assertEqual(len(files), 1)
            content = files[0].read_text(encoding="utf-8")
            self.assertIn("request_state: finished", content)
            self.assertIn("status_code: 200", content)
            self.assertIn("--- REQUEST ---", content)
            self.assertIn("automated planner", content)
            self.assertIn("discovery.orientation", content)
            self.assertIn("ad-attack skill", tasks[0]["task"])

    def test_fill_writes_http_error_md(self) -> None:
        tasks = tasks_from_schedule(["09:11"])
        client = self._client(
            AgentRequestError(
                "LLM API (xlc-proxy) returned HTTP 429",
                status_code=429,
                response_text='{"error":"Too Many Requests"}',
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            with self.assertRaises(RuntimeError):
                fill_next_batch(
                    tasks,
                    batch_size=1,
                    agent_client=client,
                    system_prompt="You are an automated planner",
                    prompt_template="Use the ad-attack skill",
                    state={},
                    max_attempts=1,
                    logs_dir=logs_dir,
                    day=date(2026, 9, 10),
                )
            files = list((logs_dir / "request_task_LLM_2026-09-10").glob("*_1.md"))
            self.assertEqual(len(files), 1)
            content = files[0].read_text(encoding="utf-8")
            self.assertIn("request_state: failed", content)
            self.assertIn("status_code: 429", content)
            self.assertIn("Too Many Requests", content)
            self.assertEqual(tasks[0]["task"], "")

    def test_second_fill_uses_batch_two_filename(self) -> None:
        tasks = tasks_from_schedule(["09:11", "09:22", "10:01", "14:07", "15:20", "16:33"])
        first_tasks = [
            "Use the ad-discovery skill: execute discovery.orientation against domain.",
            "Use the ad-discovery skill: execute discovery.host-scan against subnet 172.16.24.0/24.",
            "Use the ad-discovery skill: execute discovery.password-policy against domain.",
            "Use the ad-discovery skill: execute discovery.trust-enum against domain.",
            "Use the ad-discovery skill: execute discovery.security-software against domain.",
        ]
        remainder = "Use the ad-discovery skill: execute discovery.local-groups against domain."
        first = [
            AgentResponse(
                model="test",
                response_text=json.dumps({"tasks": first_tasks}),
                status_code=200,
                elapsed_seconds=0.1,
                raw_response_text="{}",
            )
        ]
        second = [
            AgentResponse(
                model="test",
                response_text=json.dumps({"tasks": [remainder]}),
                status_code=200,
                elapsed_seconds=0.1,
                raw_response_text="{}",
            )
        ]
        client = mock.Mock()
        client.provider_name = "xlc-proxy"
        client.model = "deepseek-v4-pro"
        client.api_base_url = "https://example.invalid"
        client.request_completion.side_effect = first + second
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            day = date(2026, 9, 10)
            fill_next_batch(
                tasks,
                batch_size=5,
                agent_client=client,
                system_prompt="planner",
                prompt_template="template",
                state={},
                max_attempts=1,
                logs_dir=logs_dir,
                day=day,
                slot_batch_size=5,
            )
            fill_next_batch(
                tasks,
                batch_size=5,
                agent_client=client,
                system_prompt="planner",
                prompt_template="template",
                state={},
                max_attempts=1,
                logs_dir=logs_dir,
                day=day,
                slot_batch_size=5,
            )
            folder = logs_dir / "request_task_LLM_2026-09-10"
            batch_one = list(folder.glob("*_1.md"))
            batch_two = list(folder.glob("*_2.md"))
            self.assertEqual(len(batch_one), 1)
            self.assertEqual(len(batch_two), 1)
            self.assertIn("batch: 1", batch_one[0].read_text(encoding="utf-8"))
            self.assertIn("batch: 2", batch_two[0].read_text(encoding="utf-8"))
            self.assertEqual(tasks[5]["task"], remainder)


def _foothold_state() -> dict:
    return {
        "domain": {"name": "ndrtest.local", "dc_ip": "172.16.24.11"},
        "hosts": [
            {
                "ip": "172.16.24.21",
                "fqdn": "pc.ndrtest.local",
                "open_ports": [445],
                "discovered_files": [
                    {
                        "path": "C:\\HolyFW\\Documents\\Finance\\annual-report.bin",
                        "collected": False,
                    }
                ],
            }
        ],
        "users": [{"username": "alice", "password": "secret"}],
    }


def _query(name: str) -> str:
    return (
        "Use the ad-lateral skill: using the password of user alice, "
        f"execute lateral.remote-query against host 172.16.24.21 query {name}."
    )


class PlannerConstraintTests(unittest.TestCase):
    def test_preferred_auth_prefers_password_backed_admin(self) -> None:
        state = {
            "users": [
                {"username": "alice", "password": "pw"},
                {"username": "Administrator", "password": "admin-pw", "is_domain_admin": True},
            ]
        }
        picked = preferred_auth_credential(state)
        assert picked is not None
        self.assertEqual(picked["username"], "Administrator")
        self.assertEqual(picked["field"], "password")
        self.assertNotIn("admin-pw", json.dumps(picked))
        self.assertEqual(
            preferred_auth_credential({"users": [{"username": "alice", "password": "pw"}]})["username"],
            "alice",
        )
        self.assertIsNone(
            preferred_auth_credential({"users": [{"username": "Administrator", "is_domain_admin": True}]})
        )

    def test_steal_accepts_fqdn_dc_target_and_share_path(self) -> None:
        state = {
            "domain": {
                "name": "ndrtest.local",
                "dc_ip": "172.16.24.11",
                "dc_fqdn": "i1-dc1-c01.ndrtest.local",
            },
            "hosts": [
                {"ip": "172.16.24.34", "fqdn": "i1-pc4-c10.ndrtest.local"},
            ],
            "users": [{"username": "alice", "password": "secret"}],
        }
        now = datetime(2026, 8, 23, 11, 0)
        tasks = [
            {
                "task": "Use the ad-discovery skill: execute discovery.orientation against domain.",
                "completed_at": "2026-08-23T09:00:00",
                "status": "success",
                "planned_time": "09:00",
                "started_at": "2026-08-23T09:00:00",
                "task_id": "d" * 16,
            }
        ]
        dc_task = (
            r"Use the ad-steal skill: using the password of user alice, execute steal.smb "
            r"against host i1-dc1-c01.ndrtest.local "
            r"path \\i1-dc1-c01.ndrtest.local\Company_Data\HR-Private."
        )
        desk_task = (
            r"Use the ad-steal skill: using the password of user alice, execute steal.smb "
            r"against host i1-pc4-c10.ndrtest.local "
            r"path C:\Users\hr\Desktop\role_private_files."
        )
        kept, reasons, _quota = filter_planner_batch(
            [dc_task, desk_task],
            state=state,
            tasks=tasks,
            batch_size=3,
            now=now,
        )
        self.assertEqual(kept, [dc_task, desk_task], reasons)
        self.assertFalse(any("steal host" in reason or "steal path" in reason for reason in reasons))

    def test_query_and_path_are_different_signatures(self) -> None:
        systeminfo = parse_task_action(_query("systeminfo"))
        whoami = parse_task_action(_query("whoami"))
        directory = parse_task_action(
            "Use the ad-lateral skill: using the password of user alice, "
            "execute lateral.remote-query against host 172.16.24.21 query dir path C:\\HolyFW."
        )
        self.assertIsNotNone(systeminfo)
        self.assertIsNotNone(whoami)
        self.assertIsNotNone(directory)
        assert systeminfo is not None and whoami is not None and directory is not None
        self.assertNotEqual(action_signature(systeminfo), action_signature(whoami))
        self.assertNotEqual(action_signature(systeminfo), action_signature(directory))
        self.assertIn("query=dir", action_signature(directory))
        self.assertIn("path=c:\\holyfw", action_signature(directory))

    def test_success_cooldown_blocks_same_signature(self) -> None:
        text = "Use the ad-discovery skill: execute discovery.orientation against domain."
        now = datetime(2026, 8, 23, 12, 0)
        tasks = [
            {
                "task": text,
                "completed_at": "2026-08-23T10:00:00",
                "status": "success",
                "planned_time": "09:00",
                "started_at": "2026-08-23T10:00:00",
                "task_id": "a" * 16,
            }
        ]
        kept, reasons, _quota = filter_planner_batch(
            [text],
            state={},
            tasks=tasks,
            batch_size=1,
            now=now,
        )
        self.assertEqual(kept, [])
        self.assertTrue(any(reason.startswith("cooldown:") for reason in reasons))

    def test_failure_cooldown_is_shorter_than_discovery_success(self) -> None:
        text = "Use the ad-discovery skill: execute discovery.orientation against domain."
        now = datetime(2026, 8, 23, 12, 0)
        tasks = [
            {
                "task": text,
                "completed_at": "2026-08-23T09:00:00",
                "status": "failed",
                "planned_time": "09:00",
                "started_at": "2026-08-23T09:00:00",
                "task_id": "b" * 16,
            }
        ]
        kept, _reasons, _quota = filter_planner_batch(
            [text],
            state={},
            tasks=tasks,
            batch_size=1,
            now=now,
        )
        self.assertEqual(kept, [text])

    def test_share_enum_success_uses_its_own_cooldown(self) -> None:
        text = (
            "Use the ad-discovery skill: using the password of user alice, "
            "execute discovery.share-enum against host 172.16.24.21."
        )
        now = datetime(2026, 8, 23, 12, 0)
        recent = {
            "task": text,
            "completed_at": "2026-08-23T11:00:00",
            "status": "success",
            "planned_time": "11:00",
            "started_at": "2026-08-23T11:00:00",
            "task_id": "c" * 16,
        }
        blocked, reasons, _quota = filter_planner_batch(
            [text],
            state={},
            tasks=[recent],
            batch_size=1,
            now=now,
        )
        self.assertEqual(blocked, [])
        self.assertTrue(any(reason.startswith("cooldown:") for reason in reasons))
        older = dict(recent)
        older["completed_at"] = "2026-08-23T07:00:00"
        allowed, _reasons, _quota = filter_planner_batch(
            [text],
            state={},
            tasks=[older],
            batch_size=1,
            now=now,
        )
        self.assertEqual(allowed, [text])

    def test_stale_host_discovery_skips_cooldown(self) -> None:
        text = "Use the ad-discovery skill: execute discovery.port-scan against host 172.16.24.21."
        now = datetime(2026, 8, 23, 12, 0)
        tasks = [
            {
                "task": text,
                "completed_at": "2026-08-23T11:30:00",
                "status": "success",
                "planned_time": "11:30",
                "started_at": "2026-08-23T11:30:00",
                "task_id": "d" * 16,
            }
        ]
        state = {"hosts": [{"ip": "172.16.24.21", "stale": True}]}
        kept, _reasons, _quota = filter_planner_batch(
            [text],
            state=state,
            tasks=tasks,
            batch_size=1,
            now=now,
        )
        self.assertEqual(kept, [text])

    def test_foothold_limits_discovery_and_requires_follow_on_work(self) -> None:
        scans = [
            "Use the ad-discovery skill: execute discovery.password-policy against domain.",
            "Use the ad-discovery skill: execute discovery.trust-enum against domain.",
            "Use the ad-discovery skill: execute discovery.group-enum against domain.",
        ]
        history = {
            "task": (
                "Use the ad-lateral skill: using the password of user alice, "
                "execute lateral.exec-wmiexec against host 172.16.24.21."
            ),
            "completed_at": "2026-08-23T08:00:00",
            "status": "success",
            "planned_time": "08:00",
            "started_at": "2026-08-23T08:00:00",
            "task_id": "e" * 16,
        }
        kept, reasons, quota_met = filter_planner_batch(
            scans,
            state=_foothold_state(),
            tasks=[history],
            batch_size=3,
            now=datetime(2026, 8, 23, 12, 0),
        )
        self.assertEqual(len(kept), 1)
        self.assertFalse(quota_met)
        self.assertTrue(any(reason.startswith("discovery quota:") for reason in reasons))
        self.assertTrue(any("collection or lateral" in reason for reason in reasons))

    def test_download_requires_an_uncollected_discovered_path(self) -> None:
        download = (
            "Use the ad-collection skill: using the password of user alice, "
            "execute collection.local-file-download against host 172.16.24.21 "
            "path C:\\HolyFW\\Documents\\Finance\\annual-report.bin."
        )
        missing = (
            "Use the ad-collection skill: using the password of user alice, "
            "execute collection.local-file-download against host 172.16.24.21 "
            "path C:\\HolyFW\\missing.bin."
        )
        now = datetime(2026, 8, 23, 12, 0)
        history = {
            "task": "Use the ad-discovery skill: execute discovery.orientation against domain.",
            "completed_at": "2026-08-23T08:00:00",
            "status": "success",
            "planned_time": "08:00",
            "started_at": "2026-08-23T08:00:00",
            "task_id": "f" * 16,
        }
        kept, _reasons, quota_met = filter_planner_batch(
            [download, _query("systeminfo")],
            state=_foothold_state(),
            tasks=[history],
            batch_size=2,
            now=now,
        )
        self.assertEqual(kept, [download, _query("systeminfo")])
        self.assertTrue(quota_met)
        rejected, reasons, _quota = filter_planner_batch(
            [missing],
            state=_foothold_state(),
            tasks=[history],
            batch_size=1,
            now=now,
        )
        self.assertEqual(rejected, [])
        self.assertTrue(any("not an uncollected discovered file" in reason for reason in reasons))
        collected = _foothold_state()
        collected["hosts"][0]["discovered_files"][0]["collected"] = True
        already, reasons, _quota = filter_planner_batch(
            [download],
            state=collected,
            tasks=[history],
            batch_size=1,
            now=now,
        )
        self.assertEqual(already, [])
        self.assertTrue(any("already collected" in reason for reason in reasons))

    def test_progress_marks_file_collected_and_advances_objective(self) -> None:
        state = _foothold_state()
        item = {
            "status": "success",
            "task": (
                "Use the ad-collection skill: using the password of user alice, "
                "execute collection.local-file-download against host 172.16.24.21 "
                "path C:\\HolyFW\\Documents\\Finance\\annual-report.bin."
            ),
        }
        self.assertTrue(record_campaign_progress(state, item))
        self.assertTrue(state["hosts"][0]["discovered_files"][0]["collected"])
        objective = state["campaign"]["objectives"][0]
        self.assertEqual(objective["id"], "employee-documents")
        self.assertEqual(objective["progress"]["files"], 1)
        self.assertIn("172.16.24.21", objective["progress"]["hosts"])
        self.assertFalse(record_campaign_progress(state, item))

    def test_executed_today_keeps_same_day_task_text(self) -> None:
        now = datetime(2026, 8, 23, 12, 0)
        today = {
            "task": "Use the ad-lateral skill: using the password of user alice, execute lateral.exec-wmiexec against host 172.16.24.21.",
            "completed_at": "2026-08-23T09:00:00",
            "status": "success",
            "technique_id": "lateral.exec-wmiexec",
            "planned_time": "09:00",
            "started_at": "2026-08-23T09:00:00",
            "task_id": "e" * 16,
        }
        yesterday = dict(today)
        yesterday["completed_at"] = "2026-08-22T09:00:00"
        yesterday["task"] = "Use the ad-discovery skill: execute discovery.orientation against domain."
        rows = executed_today([yesterday, today], now=now)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["task"], today["task"])
        self.assertEqual(rows[0]["technique_id"], "lateral.exec-wmiexec")

    def test_opening_probe_keeps_user_enum_and_drops_shells(self) -> None:
        now = datetime(2026, 8, 23, 12, 0)
        user_enum = (
            "Use the ad-discovery skill: using the password of user alice, "
            "execute discovery.user-enum-ldap against domain."
        )
        share = (
            "Use the ad-discovery skill: using the password of user alice, "
            "execute discovery.share-enum against host 172.16.24.21."
        )
        shell = (
            "Use the ad-lateral skill: using the password of user alice, "
            "execute lateral.exec-wmiexec against host 172.16.24.21."
        )
        kept, reasons, quota_met = filter_planner_batch(
            [shell, user_enum, share],
            state=_foothold_state(),
            tasks=[],
            batch_size=3,
            now=now,
        )
        self.assertEqual(kept, [user_enum, share])
        self.assertTrue(quota_met)
        self.assertTrue(any(reason.startswith("opening probe:") for reason in reasons))
        scans = [
            "Use the ad-discovery skill: execute discovery.password-policy against domain.",
            "Use the ad-discovery skill: execute discovery.group-enum against domain.",
            "Use the ad-discovery skill: execute discovery.trust-enum against domain.",
        ]
        _kept, reasons, quota_met = filter_planner_batch(
            scans,
            state=_foothold_state(),
            tasks=[],
            batch_size=3,
            now=now,
        )
        self.assertFalse(quota_met)
        self.assertTrue(any("username enumeration" in reason for reason in reasons))

    def test_steal_path_must_be_role_private_files(self) -> None:
        now = datetime(2026, 8, 23, 12, 0)
        history = {
            "task": "Use the ad-discovery skill: execute discovery.orientation against domain.",
            "completed_at": "2026-08-23T08:00:00",
            "status": "success",
            "planned_time": "08:00",
            "started_at": "2026-08-23T08:00:00",
            "task_id": "a" * 16,
        }
        directory = (
            "Use the ad-steal skill: using the password of user alice, "
            "execute steal.smb against host 172.16.24.21 "
            "path C:\\Users\\hr\\Desktop\\role_private_files."
        )
        invented = (
            "Use the ad-steal skill: using the password of user alice, "
            "execute steal.smb against host 172.16.24.21 "
            "path C:\\Users\\hr\\Desktop\\role_private_files\\missing.docx."
        )
        outside = (
            "Use the ad-steal skill: using the password of user alice, "
            "execute steal.smb against host 172.16.24.21 "
            "path C:\\HolyFW\\Documents\\Finance\\annual-report.bin."
        )
        state = _foothold_state()
        state["hosts"][0]["discovered_files"].append(
            {
                "path": "C:\\Users\\hr\\Desktop\\role_private_files\\staffing-notes.docx",
                "collected": False,
            }
        )
        known = (
            "Use the ad-steal skill: using the password of user alice, "
            "execute steal.smb against host 172.16.24.21 "
            "path C:\\Users\\hr\\Desktop\\role_private_files\\staffing-notes.docx."
        )
        sftp = (
            "Use the ad-steal skill: using the password of user alice, "
            "execute steal.sftp against host 172.16.24.21 "
            "path C:\\Users\\hr\\Desktop\\role_private_files."
        )
        kept, reasons, _quota = filter_planner_batch(
            [directory, invented, outside, sftp, known],
            state=state,
            tasks=[history],
            batch_size=5,
            now=now,
        )
        self.assertEqual(kept, [directory, known])
        self.assertTrue(any("not an uncollected discovered file" in reason for reason in reasons))
        self.assertTrue(any("must be under Desktop" in reason for reason in reasons))
        self.assertTrue(any("sftp requires port 22" in reason for reason in reasons))
        share = (
            "Use the ad-steal skill: using the password of user alice, "
            "execute steal.smb against host 172.16.24.11 "
            "path \\\\172.16.24.11\\Company_Data\\HR-Private."
        )
        share_file = (
            "Use the ad-steal skill: using the password of user alice, "
            "execute steal.smb against host 172.16.24.11 "
            "path \\\\172.16.24.11\\Company_Data\\Exchange\\ledger-notes.docx."
        )
        member_share = (
            "Use the ad-steal skill: using the password of user alice, "
            "execute steal.smb against host 172.16.24.21 "
            "path \\\\172.16.24.11\\Company_Data\\Public."
        )
        share_sftp = (
            "Use the ad-steal skill: using the password of user alice, "
            "execute steal.sftp against host 172.16.24.11 "
            "path \\\\172.16.24.11\\Company_Data\\HR-Private."
        )
        state["hosts"].append(
            {
                "ip": "172.16.24.11",
                "role": "dc",
                "open_ports": [445],
                "discovered_files": [
                    {
                        "path": "\\\\172.16.24.11\\Company_Data\\Exchange\\ledger-notes.docx",
                        "collected": False,
                    }
                ],
            }
        )
        kept, reasons, _quota = filter_planner_batch(
            [member_share, share, share_file, share_sftp],
            state=state,
            tasks=[history],
            batch_size=4,
            now=now,
        )
        self.assertEqual(kept, [share, share_file])
        self.assertTrue(any("targets the domain controller" in reason for reason in reasons))
        self.assertTrue(any("Company_Data theft uses SMB" in reason for reason in reasons))


ROOT = Path(__file__).resolve().parents[1]
REPLACEMENT = "Use the ad-discovery skill: execute discovery.orientation against domain."
REMOVED_TECHNIQUES = frozenset({
    "persistence.reset-password",
    "persistence.rbcd",
    "privesc.zerologon",
    "persistence.wmi-event",
    "privesc.backup-ntds",
    "privesc.printnightmare",
    "persistence.golden-ticket",
    "persistence.silver-ticket",
    "persistence.add-computer",
    "persistence.service",
    "persistence.add-user",
    "persistence.local-user",
    "persistence.scheduled-task",
    "persistence.run-key",
    "persistence.startup-folder",
    "persistence.bits-job",
})


def removed_task(technique: str) -> str:
    skill = "ad-persistence" if technique.startswith("persistence.") else "ad-privesc"
    return f"Use the {skill} skill: execute {technique} against domain."


class RemovedAttackerTechniqueTests(unittest.TestCase):
    def test_catalogs_and_prompts_exclude_removed_techniques(self) -> None:
        self.assertTrue(REMOVED_TECHNIQUES.isdisjoint(SUPPORTED_TECHNIQUES))
        resources = (
            ROOT / "attacker" / "attacker_prompt_template.md",
            ROOT / "attacker" / "generator_system.md",
            ROOT / "attacker" / "skills" / "ad-privesc" / "SKILL.md",
            ROOT / "attacker" / "skills" / "ad-attack" / "SKILL.md",
        )
        for resource in resources:
            content = resource.read_text(encoding="utf-8")
            for technique in REMOVED_TECHNIQUES:
                with self.subTest(resource=resource.name, technique=technique):
                    self.assertNotIn(technique, content)
        self.assertIn("credential.ntds-dit", (ROOT / "attacker" / "skills" / "ad-credential" / "SKILL.md").read_text(encoding="utf-8"))
        self.assertFalse((ROOT / "attacker" / "skills" / "ad-persistence" / "SKILL.md").exists())

    def test_planner_rejects_every_removed_technique(self) -> None:
        texts = [removed_task(technique) for technique in REMOVED_TECHNIQUES]
        kept, reasons, _quota = filter_planner_batch(
            texts, state={}, tasks=[], batch_size=len(texts),
            now=datetime(2026, 12, 11, 12, tzinfo=timezone.utc),
        )
        self.assertEqual(kept, [])
        for technique in REMOVED_TECHNIQUES:
            self.assertIn(f"unsupported technique: {technique}", reasons)

    def test_generator_retries_after_removed_technique(self) -> None:
        client = mock.Mock()
        client.provider_name = "test"
        client.model = "test"
        client.api_base_url = "https://example.invalid"
        client.request_completion.side_effect = [
            mock.Mock(response_text=json.dumps({"tasks": [removed_task("privesc.zerologon")]}),
                      status_code=200, finish_reason="stop", raw_response_text=""),
            mock.Mock(response_text=json.dumps({"tasks": [REPLACEMENT]}),
                      status_code=200, finish_reason="stop", raw_response_text=""),
        ]
        result = request_task_batch(
            batch_size=1, tasks=[], agent_client=client, system_prompt="planner",
            prompt_template="catalog", state={}, max_attempts=2,
            lab_nets=("172.16.24.0/24",), now=datetime(2026, 12, 11, 12),
        )
        self.assertEqual(result, [REPLACEMENT])
        self.assertEqual(client.request_completion.call_count, 2)

    def test_direct_execution_never_starts_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for technique in REMOVED_TECHNIQUES:
                with self.subTest(technique=technique):
                    runner = mock.Mock()
                    item = {"task": removed_task(technique), "planned_time": "12:00"}
                    execute_task(item, logs_dir=Path(tmp), timeout_seconds=1, runner=runner)
                    runner.assert_not_called()
                    self.assertEqual(item["status"], "failed")
                    self.assertEqual(item["started_at"], "")
                    self.assertEqual(item["exit_code"], str(MISSING_EXIT_CODE))
                    self.assertTrue((Path(tmp) / date.today().isoformat() / f"{item['task_id']}.md").is_file())
                    with mock.patch("attacker.execute.subprocess.run") as subprocess_run:
                        code, output, _stderr = run_opencode(item["task"], 1)
                    self.assertEqual(code, MISSING_EXIT_CODE)
                    self.assertIn(technique, output)
                    subprocess_run.assert_not_called()

    def test_unknown_and_mismatched_tasks_do_not_execute(self) -> None:
        valid = REPLACEMENT
        cases = (
            ("Use the ad-discovery skill: execute discovery.unknown against domain.", ""),
            ("unparsed task", ""),
            (valid, "privesc.zerologon"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for task, recorded_id in cases:
                with self.subTest(task=task, recorded_id=recorded_id):
                    runner = mock.Mock()
                    item = {"task": task, "technique_id": recorded_id, "planned_time": "12:00"}
                    execute_task(item, logs_dir=Path(tmp), timeout_seconds=1, runner=runner)
                    runner.assert_not_called()
                    self.assertEqual(item["status"], "failed")
                    self.assertEqual(item["started_at"], "")

    def test_reconcile_preserves_history_and_releases_only_unstarted(self) -> None:
        tasks = tasks_from_schedule(["09:00", "10:00", "11:00"])
        tasks[0].update(task=removed_task("persistence.wmi-event"), technique_id="persistence.wmi-event", status="pending")
        tasks[1].update(task=removed_task("privesc.zerologon"), started_at="2026-12-11T10:00:00+08:00")
        tasks[2].update(task=removed_task("privesc.printnightmare"), completed_at="2026-12-11T11:05:00+08:00", status="success")
        original_ids = [task["task_id"] for task in tasks]
        cleared, closed = reconcile_unsupported_tasks(tasks)
        self.assertEqual(cleared, {original_ids[0]})
        self.assertEqual(closed, 1)
        self.assertEqual([task["task_id"] for task in tasks], original_ids)
        self.assertEqual([task["planned_time"] for task in tasks], ["09:00", "10:00", "11:00"])
        self.assertEqual(tasks[0]["task"], "")
        self.assertNotIn("technique_id", tasks[0])
        self.assertEqual(tasks[1]["status"], "failed")
        self.assertIn("review prior execution", tasks[1]["failure_reason"])
        self.assertEqual(tasks[1]["started_at"], "2026-12-11T10:00:00+08:00")
        self.assertEqual(tasks[2]["status"], "success")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tasks_12-11.json"
            save_attacker_tasks(path, tasks)
            self.assertEqual(load_attacker_tasks(path)[1]["failure_reason"], tasks[1]["failure_reason"])

    def test_run_loop_refills_old_slot_before_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            data_dir = workspace / "role_task"
            data_dir.mkdir()
            path = data_dir / "tasks_12-11.json"
            tasks = tasks_from_schedule(["09:00", "10:00"])
            tasks[0]["task"] = removed_task("privesc.backup-ntds")
            tasks[1]["task"] = REPLACEMENT
            old_id = tasks[0]["task_id"]
            save_attacker_tasks(path, tasks)
            events = []

            def fill(current, size):
                events.append("fill")
                self.assertEqual(size, 1)
                current[0]["task"] = REPLACEMENT
                return current

            def execute(item):
                events.append("execute")
                self.assertEqual(item["task"], REPLACEMENT)
                item["started_at"] = "start"
                item["completed_at"] = "done"

            config = {"batch_size": 2, "generator": {"time_model": {"tasks_per_role": 2}},
                      "paths": {"data_dir": "role_task", "logs_dir": "logs"}}
            with mock.patch("attacker.runtime.resolve_workspace", return_value=workspace):
                self.assertEqual(run_loop(config=config, day=date(2026, 12, 11),
                                          now_fn=lambda: datetime(2026, 12, 11, 12),
                                          fill_batch=fill, execute_one=execute), 0)
            self.assertEqual(events, ["fill", "execute", "execute"])
            self.assertEqual(load_attacker_tasks(path)[0]["task_id"], old_id)

    def test_failed_regeneration_leaves_a_saved_empty_slot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            data_dir = workspace / "role_task"
            data_dir.mkdir()
            path = data_dir / "tasks_12-11.json"
            tasks = tasks_from_schedule(["09:00"])
            tasks[0]["task"] = removed_task("persistence.rbcd")
            old_id = tasks[0]["task_id"]
            save_attacker_tasks(path, tasks)
            config = {"batch_size": 1, "generator": {"time_model": {"tasks_per_role": 1}},
                      "paths": {"data_dir": "role_task", "logs_dir": "logs"}}
            with mock.patch("attacker.runtime.resolve_workspace", return_value=workspace):
                with self.assertRaisesRegex(RuntimeError, "generation unavailable"):
                    run_loop(config=config, day=date(2026, 12, 11),
                             now_fn=lambda: datetime(2026, 12, 11, 12),
                             fill_batch=mock.Mock(side_effect=RuntimeError("generation unavailable")),
                             execute_one=mock.Mock())
            saved = load_attacker_tasks(path)[0]
            self.assertEqual(saved["task_id"], old_id)
            self.assertEqual(saved["planned_time"], "09:00")
            self.assertEqual(saved["task"], "")

if __name__ == "__main__":
    unittest.main()
