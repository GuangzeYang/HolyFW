#!/usr/bin/env python3
"""Regression tests for commander refactor modules."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from unittest import mock

import common.deepseek_client as deepseek_client
import commander.role_task_generation as role_task_generation
from common.agent_request_abc import AgentRequestABC, AgentRequestError, AgentResponse, AgentTimeoutError
from common.deepseek_client import DeepSeekAgentClient, DeepSeekConfig
from commander.domain import STATUS_PLANNED, STATUS_WAITING
from commander.logging_setup import write_interactive_log
from commander.policies import EarliestPendingSelectionPolicy, task_needs_dispatch
from commander.role_file_service import RoleTaskFileService
from commander.role_task_generation import RoleTaskGenerationResult

try:
    from commander.repository import DailyTaskRepository
except ModuleNotFoundError:
    DailyTaskRepository = None
from common import (
    build_controlled_task_file_paths,
    build_role_task_prompt,
    classify_validation_failure,
    extract_json_object,
    extract_react_finish_json,
    format_task_generation_constraints,
    format_validation_feedback,
    validate_generated_task_file,
    validate_role_tasks,
)
from commander.prompt_catalog import assemble_generation_payload, build_react_generation_messages

REPO_ROOT = Path(__file__).resolve().parent.parent
CONSTRAINTS_PATH = REPO_ROOT / "task_generation_constraints.md"
CONSTRAINTS_TEMPLATE = CONSTRAINTS_PATH.read_text(encoding="utf-8")


class PolicyTests(unittest.TestCase):
    def test_loaded_without_issued_at_is_pending(self) -> None:
        task = {
            "is_load": True,
            "task_id": "aabbccddeeff0011",
            "status": "planned",
        }
        self.assertTrue(task_needs_dispatch(task))

    def test_policy_finds_earliest_pending_index(self) -> None:
        policy = EarliestPendingSelectionPolicy()
        tasks = [
            {"is_load": True, "task_id": "abc12345", "status": "waiting", "issued_at": "now"},
            {"is_load": True, "task_id": "def12345", "status": "planned"},
            {"is_load": False, "task_id": "ghi12345", "status": "planned"},
        ]
        self.assertEqual(policy.find_next_pending_index(tasks), 1)
        self.assertEqual(policy.find_next_pending_index(tasks, start_index=2), 2)


@unittest.skipIf(DailyTaskRepository is None, "filelock is not installed in this environment")
class RepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp_dir.name)
        self.repo = DailyTaskRepository(self.data_dir)
        self.today = date.today().isoformat()

        initial = {
            "hr": [
                {
                    "time": "09:01",
                    "is_load": True,
                    "task": "t1",
                    "task_id": "abc12345",
                    "status": STATUS_PLANNED,
                    "issued_at": "",
                    "expiry_time": "",
                    "completed_at": "",
                    "report_message": "",
                    "exit_code": None,
                }
            ]
        }
        self.repo.save_day(self.today, initial)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_bind_dispatched_task_updates_waiting_state(self) -> None:
        expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        self.repo.bind_dispatched_task(
            date_str=self.today,
            role="hr",
            task_id="abc12345",
            task_text="t1",
            expiry_time=expiry,
            planned_time="09:01",
        )
        data = self.repo.load_day(self.today)
        item = data["hr"][0]
        self.assertEqual(item["task_id"], "abc12345")
        self.assertEqual(item["status"], STATUS_WAITING)
        self.assertTrue(item["issued_at"])

    def test_report_requires_waiting_transition(self) -> None:
        result = self.repo.update_task_report(
            task_ref=f"{self.today}_hr_ffffffff00000000",
            status="successed",
            message="",
            exit_code=0,
        )
        self.assertFalse(result["ok"])

    def test_deadlines_from_utc_are_saved_in_beijing_time(self) -> None:
        self.repo.bind_dispatched_task(
            date_str=self.today,
            role="hr",
            task_id="abc12345",
            task_text="t1",
            expiry_time="2026-11-01T02:22:23+00:00",
        )
        item = self.repo.load_day(self.today)["hr"][0]
        self.assertEqual(item["expiry_time"], "2026-11-01T10:22:23+08:00")
        self.assertTrue(item["issued_at"].endswith("+08:00"))

        self.assertTrue(self.repo.update_task_expiry(
            self.today, "hr", "abc12345", "2026-11-01T02:19:35.406747Z",
        ))
        item = self.repo.load_day(self.today)["hr"][0]
        self.assertEqual(item["expiry_time"], "2026-11-01T10:19:35.406747+08:00")

        self.repo.update_task_report(
            f"{self.today}_hr_abc12345", "successed", "", 0,
        )
        item = self.repo.load_day(self.today)["hr"][0]
        self.assertTrue(item["completed_at"].endswith("+08:00"))

    def test_waiting_visibility_respects_expiry(self) -> None:
        future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        self.repo.bind_dispatched_task(
            date_str=self.today,
            role="hr",
            task_id="abc12345",
            task_text="t1",
            expiry_time=future,
            planned_time="09:01",
        )
        self.assertTrue(self.repo.has_active_waiting_task("hr", self.today))

    def test_expired_waiting_task_is_marked_failed(self) -> None:
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.repo.bind_dispatched_task(
            date_str=self.today,
            role="hr",
            task_id="abc12345",
            task_text="t1",
            expiry_time=past,
            planned_time="09:01",
        )

        # Existing task files may still contain deadlines written in UTC.
        data = self.repo.load_day(self.today)
        data["hr"][0]["expiry_time"] = past
        self.repo.save_day(self.today, data)

        expired = self.repo.expire_waiting_tasks(self.today)

        self.assertEqual(len(expired), 1)
        item = self.repo.load_day(self.today)["hr"][0]
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["exit_code"], -1)
        self.assertIn("deadline expired", item["report_message"])
        self.assertTrue(item["completed_at"].endswith("+08:00"))

    def test_report_overwrites_successed_with_latest_failed_result(self) -> None:
        expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        task_ref = f"{self.today}_hr_abc12345"
        self.repo.bind_dispatched_task(
            date_str=self.today,
            role="hr",
            task_id="abc12345",
            task_text="t1",
            expiry_time=expiry,
            planned_time="09:01",
        )

        first = self.repo.update_task_report(
            task_ref=task_ref,
            status="successed",
            message="first ok",
            exit_code=0,
        )
        second = self.repo.update_task_report(
            task_ref=task_ref,
            status="failed",
            message="latest failed",
            exit_code=7,
        )

        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        item = self.repo.load_day(self.today)["hr"][0]
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["report_message"], "latest failed")
        self.assertEqual(item["exit_code"], 7)
        self.assertTrue(item["completed_at"])

    def test_report_overwrites_failed_with_latest_successed_result(self) -> None:
        expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        task_ref = f"{self.today}_hr_abc12345"
        self.repo.bind_dispatched_task(
            date_str=self.today,
            role="hr",
            task_id="abc12345",
            task_text="t1",
            expiry_time=expiry,
            planned_time="09:01",
        )

        first = self.repo.update_task_report(
            task_ref=task_ref,
            status="failed",
            message="first failed",
            exit_code=1,
        )
        second = self.repo.update_task_report(
            task_ref=task_ref,
            status="successed",
            message="latest ok",
            exit_code=0,
        )

        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        item = self.repo.load_day(self.today)["hr"][0]
        self.assertEqual(item["status"], "successed")
        self.assertEqual(item["report_message"], "latest ok")
        self.assertEqual(item["exit_code"], 0)
        self.assertTrue(item["completed_at"])

    def test_atomic_index_update_applies_to_unissued_task(self) -> None:
        changed = self.repo.update_task_fields_by_index(
            date_str=self.today,
            role="hr",
            index=0,
            fields={"is_load": True, "report_message": "queued"},
            only_if_unissued=True,
        )
        self.assertTrue(changed)
        item = self.repo.load_day(self.today)["hr"][0]
        self.assertTrue(item["is_load"])
        self.assertEqual(item["report_message"], "queued")

    def test_atomic_index_update_does_not_overwrite_issued_task(self) -> None:
        expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        self.repo.bind_dispatched_task(
            date_str=self.today,
            role="hr",
            task_id="abc12345",
            task_text="t1",
            expiry_time=expiry,
            planned_time="09:01",
        )

        changed = self.repo.update_task_fields_by_index(
            date_str=self.today,
            role="hr",
            index=0,
            fields={"is_load": False, "status": STATUS_PLANNED, "issued_at": ""},
            only_if_unissued=True,
        )
        self.assertFalse(changed)

        item = self.repo.load_day(self.today)["hr"][0]
        self.assertEqual(item["task_id"], "abc12345")
        self.assertEqual(item["status"], STATUS_WAITING)

    def test_rollback_dispatched_task_restores_retryable_state(self) -> None:
        expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        self.repo.bind_dispatched_task(
            date_str=self.today,
            role="hr",
            task_id="abc12345",
            task_text="t1",
            expiry_time=expiry,
            planned_time="09:01",
        )

        rolled_back = self.repo.rollback_dispatched_task(
            self.today,
            "hr",
            "abc12345",
            "dispatch failed",
        )

        self.assertTrue(rolled_back)
        item = self.repo.load_day(self.today)["hr"][0]
        self.assertEqual(item["task_id"], "abc12345")
        self.assertEqual(item["status"], STATUS_PLANNED)
        self.assertFalse(item["is_load"])
        self.assertEqual(item["report_message"], "dispatch failed")

    def test_dispatch_binds_before_send_and_rolls_back_on_failure(self) -> None:
        import commander.dispatch as dispatch

        cfg = self.data_dir / "commander.ini"
        cfg.write_text("[hr]\nhost = 127.0.0.1\nport = 38472\n", encoding="utf-8")
        argv = [
            "dispatch.py",
            "--data-dir",
            str(self.data_dir),
            "--config",
            str(cfg),
            "--target",
            "hr",
            "--command",
            "echo ok",
            "--task",
            "t1",
            "--planned-time",
            "09:01",
        ]

        def fail_after_verifying_waiting(*args, **kwargs):
            item = self.repo.load_day(self.today)["hr"][0]
            self.assertEqual(item["task_id"], args[2].rsplit("_", 1)[-1])
            self.assertEqual(item["status"], STATUS_WAITING)
            return {"ok": False, "error": "down"}

        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch("commander.dispatch.send_to_soldier", side_effect=fail_after_verifying_waiting),
        ):
            rc = dispatch.main()

        self.assertEqual(rc, 1)
        item = self.repo.load_day(self.today)["hr"][0]
        self.assertTrue(item["task_id"])
        self.assertEqual(len(item["task_id"]), 16)
        self.assertEqual(item["status"], STATUS_PLANNED)

    def test_report_finds_task_when_task_ref_date_does_not_match_file_day(self) -> None:
        expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        self.repo.save_day(
            yesterday,
            {
                "hr": [
                    {
                        "time": "21:06",
                        "is_load": True,
                        "task": "t1",
                        "task_id": "deadbeefcafebabe",
                        "status": STATUS_WAITING,
                        "issued_at": "issued",
                        "expiry_time": expiry,
                        "completed_at": "",
                        "report_message": "",
                        "exit_code": None,
                    }
                ]
            },
        )
        result = self.repo.update_task_report(
            task_ref=f"{self.today}_hr_deadbeefcafebabe",
            status="successed",
            message="ok",
            exit_code=0,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result.get("date"), yesterday)
        item = self.repo.load_day(yesterday)["hr"][0]
        self.assertEqual(item["status"], "successed")


class LoggingSetupTests(unittest.TestCase):
    def test_write_interactive_log_uses_role_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = write_interactive_log(
                Path(tmp),
                role="hr",
                attempt=3,
                provider="deepseek",
                model="deepseek-chat",
                base_url="https://api.deepseek.com",
                status_code=200,
                finish_reason="stop",
                response_text="role work content",
                raw_response_text='{"choices":[{"message":{"content":"role work content"}}]}',
                error_text="",
                request_state="finished",
                caller="generate_role_task",
            )

            self.assertTrue(log_file.exists())
            self.assertTrue(log_file.name.startswith("hr_attempt3_"))
            self.assertTrue(log_file.name.endswith("_interactive.log"))
            content = log_file.read_text(encoding="utf-8")
            self.assertIn("role: hr", content)
            self.assertIn("attempt: 3", content)
            self.assertIn("note: interactive", content)
            self.assertIn("caller: generate_role_task", content)
            self.assertIn("model: deepseek-chat", content)
            self.assertIn("base_url: https://api.deepseek.com", content)
            self.assertIn("finish_reason: stop", content)
            self.assertIn("request_state: finished", content)
            self.assertNotIn("--- PROMPT_TEXT ---", content)
            self.assertIn("--- RESPONSE_TEXT ---", content)
            self.assertIn("role work content", content)


class FakeHTTPResponse:
    def __init__(self, payload: dict[str, object], status: int = 200) -> None:
        self.payload = payload
        self.status = status

    def read(self) -> bytes:
        return json.dumps(self.payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self) -> "FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class DeepSeekClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = DeepSeekConfig(
            api_base_url="https://api.deepseek.com",
            api_key="test-key",
            model="deepseek-chat",
            request_timeout_seconds=10,
            max_tokens=8192,
        )

    def test_request_deepseek_completion_returns_message_content(self) -> None:
        payload = {
            "model": "deepseek-chat",
            "choices": [{"message": {"content": '{"hr": []}'}, "finish_reason": "stop"}],
        }
        with mock.patch.object(
            deepseek_client.urllib.request,
            "urlopen",
            return_value=FakeHTTPResponse(payload),
        ) as mocked:
            response = DeepSeekAgentClient(self.config).request_completion("hello")

        self.assertEqual(response.model, "deepseek-chat")
        self.assertEqual(response.response_text, '{"hr": []}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.finish_reason, "stop")
        self.assertIn('"choices"', response.raw_response_text)
        request_obj = mocked.call_args.args[0]
        self.assertEqual(request_obj.full_url, "https://api.deepseek.com/chat/completions")
        request_body = json.loads(request_obj.data.decode("utf-8"))
        self.assertEqual(request_body["max_tokens"], 8192)

    def test_request_deepseek_completion_supports_content_part_lists(self) -> None:
        payload = {
            "model": "deepseek-chat",
            "choices": [
                {
                    "message": {"content": [{"text": '{"hr": '}, {"text": '[]}'}, {"type": "ignored"}]},
                    "finish_reason": "stop",
                }
            ],
        }
        with mock.patch.object(
            deepseek_client.urllib.request,
            "urlopen",
            return_value=FakeHTTPResponse(payload),
        ):
            response = DeepSeekAgentClient(self.config).request_completion("hello")
        self.assertEqual(response.response_text, '{"hr": []}')
        self.assertEqual(response.finish_reason, "stop")

    def test_request_deepseek_completion_extracts_finish_reason(self) -> None:
        payload = {
            "model": "deepseek-chat",
            "choices": [{"message": {"content": '{"hr": []}'}, "finish_reason": "length"}],
        }
        with mock.patch.object(
            deepseek_client.urllib.request,
            "urlopen",
            return_value=FakeHTTPResponse(payload),
        ):
            response = DeepSeekAgentClient(self.config).request_completion("hello")
        self.assertEqual(response.finish_reason, "length")

    def test_request_deepseek_completion_raises_api_error_on_http_error(self) -> None:
        error_body = b'{"error":"bad request"}'
        http_error = urllib.error.HTTPError(
            url="https://api.deepseek.com/chat/completions",
            code=400,
            msg="Bad Request",
            hdrs=None,
            fp=None,
        )
        http_error.read = lambda: error_body
        with mock.patch.object(deepseek_client.urllib.request, "urlopen", side_effect=http_error):
            with self.assertRaises(AgentRequestError) as ctx:
                DeepSeekAgentClient(self.config).request_completion("hello")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("bad request", ctx.exception.response_text)
        self.assertIn("LLM API (deepseek)", str(ctx.exception))

    def test_request_deepseek_completion_raises_timeout_on_url_error(self) -> None:
        with mock.patch.object(
            deepseek_client.urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError("timed out"),
        ):
            with self.assertRaises(AgentTimeoutError):
                DeepSeekAgentClient(self.config).request_completion("hello")

    def test_build_deepseek_client_reads_env_key(self) -> None:
        from common.llm_catalog import ProviderRecord

        generator_config = {
            "api_base_url": "https://api.deepseek.com",
            "api_key": "json-key-must-be-ignored",
            "model": "deepseek-chat",
            "request_timeout_seconds": 10,
            "max_tokens": 8192,
        }
        record = ProviderRecord(
            name="deepseek",
            base_url="https://api.deepseek.com",
            models="deepseek-v4-flash",
            env="DEEPSEEK_API_KEY",
            enable=True,
        )
        with (
            mock.patch.object(
                deepseek_client,
                "enabled_provider",
                return_value=("deepseek", record),
            ),
            mock.patch.object(deepseek_client, "get_user_env", return_value="env-secret"),
        ):
            client = deepseek_client.build_deepseek_client(generator_config)
        self.assertEqual(client.config.api_key, "env-secret")
        self.assertEqual(client.config.model, "deepseek-v4-flash")
        self.assertEqual(client.provider_name, "deepseek")

    def test_build_deepseek_client_posts_to_zhipu_when_selected(self) -> None:
        from common.llm_catalog import ProviderRecord

        generator_config = {
            "request_timeout_seconds": 10,
            "max_tokens": 8192,
        }
        record = ProviderRecord(
            name="zhipu",
            base_url="https://open.bigmodel.cn/api/paas/v4",
            models="GLM-4.7-Flash",
            env="ZHIPU_API_KEY",
            enable=True,
        )
        with (
            mock.patch.object(
                deepseek_client,
                "enabled_provider",
                return_value=("zhipu", record),
            ),
            mock.patch.object(deepseek_client, "get_user_env", return_value="zhipu-secret"),
        ):
            client = deepseek_client.build_deepseek_client(generator_config)
        self.assertEqual(client.provider_name, "zhipu")
        self.assertEqual(client.config.model, "GLM-4.7-Flash")
        self.assertEqual(client.config.api_base_url, "https://open.bigmodel.cn/api/paas/v4")
        payload = {
            "model": "GLM-4.7-Flash",
            "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
        }
        with mock.patch.object(
            deepseek_client.urllib.request,
            "urlopen",
            return_value=FakeHTTPResponse(payload),
        ) as mocked:
            client.request_completion("hello")
        request_obj = mocked.call_args.args[0]
        self.assertEqual(
            request_obj.full_url,
            "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        )
        body = json.loads(request_obj.data.decode("utf-8"))
        self.assertEqual(body["model"], "GLM-4.7-Flash")

    def test_proxy_provider_posts_to_catalog_url_without_joining(self) -> None:
        from common.llm_catalog import ProviderRecord

        record = ProviderRecord(
            name="xlc-proxy",
            base_url="https://api.xty.app/v1",
            models="deepseek-v4-pro",
            env="XLC_API_KEY",
            enable=True,
        )
        config = DeepSeekConfig(
            api_base_url=record.base_url,
            api_key="proxy-key",
            model=record.models,
            request_timeout_seconds=10,
            max_tokens=8192,
            provider_name=record.name,
        )
        payload = {
            "model": "deepseek-v4-pro",
            "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
        }
        with mock.patch.object(
            deepseek_client.urllib.request,
            "urlopen",
            return_value=FakeHTTPResponse(payload),
        ) as mocked:
            DeepSeekAgentClient(config).request_completion("hello")
        request_obj = mocked.call_args.args[0]
        self.assertEqual(request_obj.full_url, "https://api.xty.app/v1")

    def test_proxy_provider_posts_full_completions_url_without_stripping(self) -> None:
        from common.llm_catalog import ProviderRecord

        record = ProviderRecord(
            name="xlc-proxy",
            base_url="https://svip.xty.app/v1/chat/completions",
            models="deepseek-v4-pro",
            env="XLC_API_KEY",
            enable=True,
        )
        config = DeepSeekConfig(
            api_base_url=record.base_url,
            api_key="proxy-key",
            model=record.models,
            request_timeout_seconds=10,
            max_tokens=8192,
            provider_name=record.name,
        )
        payload = {
            "model": "deepseek-v4-pro",
            "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
        }
        with mock.patch.object(
            deepseek_client.urllib.request,
            "urlopen",
            return_value=FakeHTTPResponse(payload),
        ) as mocked:
            DeepSeekAgentClient(config).request_completion("hello")
        request_obj = mocked.call_args.args[0]
        self.assertEqual(request_obj.full_url, "https://svip.xty.app/v1/chat/completions")

    def test_build_deepseek_client_raises_when_env_missing(self) -> None:
        from common.llm_catalog import ProviderRecord

        generator_config = {
            "api_base_url": "https://api.deepseek.com",
            "model": "deepseek-chat",
            "request_timeout_seconds": 10,
            "max_tokens": 8192,
        }
        record = ProviderRecord(
            name="deepseek",
            base_url="https://api.deepseek.com",
            models="deepseek-v4-flash",
            env="DEEPSEEK_API_KEY",
            enable=True,
        )
        with (
            mock.patch.object(
                deepseek_client,
                "enabled_provider",
                return_value=("deepseek", record),
            ),
            mock.patch.object(deepseek_client, "get_user_env", return_value=""),
        ):
            with self.assertRaises(ValueError) as ctx:
                deepseek_client.build_deepseek_client(generator_config)
        self.assertIn("DEEPSEEK_API_KEY", str(ctx.exception))


class ExtractorTests(unittest.TestCase):
    def test_extract_json_object_from_wrapped_text(self) -> None:
        text = "prefix\n{\"hr\": []}\nsuffix"
        self.assertEqual(extract_json_object(text), {"hr": []})

    def test_extract_json_object_returns_none_for_invalid_text(self) -> None:
        self.assertIsNone(extract_json_object("not json"))

    def test_extract_json_object_accepts_fenced_root_object(self) -> None:
        text = "```json\n{\"hr\": [], \"accountancy\": []}\n```"
        self.assertEqual(extract_json_object(text), {"hr": [], "accountancy": []})

    def test_extract_json_object_rejects_truncated_outer_object(self) -> None:
        text = (
            "```json\n"
            "{\n"
            '    "hr": [\n'
            '        {"time": "09:07", "is_load": false, "task": "View email"}\n'
            "    ],\n"
            '    "programmer": [\n'
            '        {"time": "09:24", "is_load": false, "task": "View the IT-Dev directory"},\n'
            '        {"time": "09:41", "is_load": false\n'
        )
        self.assertIsNone(extract_json_object(text))

    def test_classify_validation_failure_distinguishes_schema_and_quality(self) -> None:
        self.assertEqual(classify_validation_failure("Missing roles: ['hr']"), "schema_fail")
        self.assertEqual(
            classify_validation_failure("Role 'hr' has 4 tasks, expected 3"),
            "quality_fail",
        )


class FileContractTests(unittest.TestCase):
    def test_build_controlled_task_file_paths_returns_candidate_and_final(self) -> None:
        candidate, final = build_controlled_task_file_paths(Path("commander/role_task"), date(2026, 4, 21))
        self.assertEqual(candidate.as_posix(), "commander/role_task/tasks_04-21.candidate.json")
        self.assertEqual(final.as_posix(), "commander/role_task/tasks_04-21.json")

    def test_validate_generated_task_file_accepts_valid_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "tasks_04-21.candidate.json"
            file_path.write_text(
                json.dumps({"hr": [{"time": "09:01", "is_load": False, "task": "Process onboarding documents"}]}, ensure_ascii=False),
                encoding="utf-8",
            )
            failure_type, reason, data, file_size = validate_generated_task_file(
                file_path,
                tasks_per_role=1,
                roles=("hr",),
            )
            self.assertIsNone(failure_type)
            self.assertIsNone(reason)
            self.assertGreater(file_size, 0)
            assert data is not None
            self.assertIn("task_id", data["hr"][0])
            self.assertTrue(data["hr"][0]["task_id"])
            self.assertEqual(data["hr"][0]["task"], "Process onboarding documents")

    def test_validate_generated_task_file_distinguishes_parse_and_schema_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parse_path = Path(tmp) / "tasks_04-21.candidate.json"
            parse_path.write_text('{"hr": [', encoding="utf-8")
            failure_type, reason, data, _ = validate_generated_task_file(
                parse_path,
                tasks_per_role=1,
                roles=("hr",),
            )
            self.assertEqual(failure_type, "parse_fail")
            self.assertIn("JSONDecodeError", reason or "")
            self.assertIsNone(data)

            schema_path = Path(tmp) / "tasks_04-22.candidate.json"
            schema_path.write_text(json.dumps([{"hr": []}]), encoding="utf-8")
            failure_type, reason, data, _ = validate_generated_task_file(
                schema_path,
                tasks_per_role=1,
                roles=("hr",),
            )
            self.assertEqual(failure_type, "schema_fail")
            self.assertIn("Generated JSON must be a dictionary", reason or "")
            self.assertIn("Failure reason:", reason or "")
            self.assertIn("Required change:", reason or "")
            self.assertIsNone(data)

    def test_validate_generated_task_file_rejects_too_many_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "tasks_04-23.candidate.json"
            file_path.write_text(
                json.dumps(
                    {
                        "hr": [
                            {"time": "09:01", "is_load": False, "task": "a"},
                            {"time": "09:13", "is_load": False, "task": "b"},
                            {"time": "09:26", "is_load": False, "task": "c"},
                            {"time": "09:39", "is_load": False, "task": "d"},
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            failure_type, reason, data, _ = validate_generated_task_file(
                file_path,
                tasks_per_role=3,
                roles=("hr",),
            )
            self.assertEqual(failure_type, "quality_fail")
            self.assertIn("Role 'hr' has 4 tasks, expected 3", reason or "")
            self.assertIn("Failure reason:", reason or "")
            self.assertIn("Required change:", reason or "")
            self.assertIn("list length is 3", reason or "")
            self.assertIsNone(data)

    def test_validate_generated_task_file_sorts_preserved_times_before_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "tasks_04-24.candidate.json"
            file_path.write_text(
                json.dumps(
                    {
                        "hr": [
                            {"time": "09:31", "is_load": False, "task": "later"},
                            {"time": "09:01", "is_load": True, "task": "earlier"},
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            failure_type, reason, data, _ = validate_generated_task_file(
                file_path,
                tasks_per_role=2,
                roles=("hr",),
                preserve_generated_times=True,
            )
            self.assertIsNone(failure_type)
            self.assertIsNone(reason)
            assert data is not None
            self.assertEqual([task["time"] for task in data["hr"]], ["09:01", "09:31"])
            self.assertEqual([task["task"] for task in data["hr"]], ["earlier", "later"])
            self.assertEqual([task["is_load"] for task in data["hr"]], [True, False])

    def test_validate_generated_task_file_still_rejects_duplicate_times_after_sorting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "tasks_04-25.candidate.json"
            file_path.write_text(
                json.dumps(
                    {
                        "hr": [
                            {"time": "09:01", "is_load": False, "task": "first"},
                            {"time": "09:01", "is_load": True, "task": "second"},
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            failure_type, reason, data, _ = validate_generated_task_file(
                file_path,
                tasks_per_role=2,
                roles=("hr",),
                preserve_generated_times=True,
            )
            self.assertEqual(failure_type, "quality_fail")
            self.assertIn("Role 'hr' tasks are not strictly increasing", reason or "")
            self.assertIn("Failure reason:", reason or "")
            self.assertIn("Required change:", reason or "")
            self.assertIsNone(data)


def _complete_task(task: str = "do work", *, time: str = "09:01") -> dict[str, object]:
    return {
        "time": time,
        "is_load": False,
        "task": task,
        "task_id": "aabbccddeeff0011",
        "status": "planned",
        "issued_at": "",
        "expiry_time": "",
        "completed_at": "",
        "report_message": "",
        "exit_code": None,
    }


class ValidationFeedbackTests(unittest.TestCase):
    def test_validate_role_tasks_empty_task_includes_reason_and_change(self) -> None:
        valid, reason = validate_role_tasks(
            {"hr": [_complete_task("")]},
            tasks_per_role=1,
            roles=("hr",),
        )
        self.assertFalse(valid)
        self.assertIn("Failure reason:", reason or "")
        self.assertIn("Required change:", reason or "")
        self.assertIn("has empty task", reason or "")
        self.assertIn("Fill index 0", reason or "")
        self.assertIn("list length 1", reason or "")

    def test_validate_role_tasks_not_a_list_includes_reason_and_change(self) -> None:
        valid, reason = validate_role_tasks(
            {"hr": {"task": "not a list"}},
            tasks_per_role=2,
            roles=("hr",),
        )
        self.assertFalse(valid)
        self.assertIn("Failure reason:", reason or "")
        self.assertIn("Required change:", reason or "")
        self.assertIn("data is not a list", reason or "")
        self.assertIn("exactly 2 items", reason or "")

    def test_validate_role_tasks_count_mismatch_includes_reason_and_change(self) -> None:
        valid, reason = validate_role_tasks(
            {"hr": [_complete_task("one"), _complete_task("two", time="09:17")]},
            tasks_per_role=3,
            roles=("hr",),
        )
        self.assertFalse(valid)
        self.assertIn("Failure reason:", reason or "")
        self.assertIn("Required change:", reason or "")
        self.assertIn("has 2 tasks, expected 3", reason or "")
        self.assertIn("list length is 3", reason or "")

    def test_classify_validation_failure_reads_formatted_schema_markers(self) -> None:
        self.assertEqual(
            classify_validation_failure(
                format_validation_feedback(
                    reason="Role 'hr' task#0 has empty task",
                    required_change="Fill index 0",
                )
            ),
            "schema_fail",
        )
        self.assertEqual(
            classify_validation_failure(
                format_validation_feedback(
                    reason="Role 'hr' has 4 tasks, expected 3",
                    required_change="Keep length 3",
                )
            ),
            "quality_fail",
        )


class PromptTests(unittest.TestCase):
    def test_constraints_require_react_finish_and_time_keyed_items(self) -> None:
        prompt = format_task_generation_constraints(
            CONSTRAINTS_TEMPLATE,
            roles=("hr",),
            tasks_per_role=2,
        )
        self.assertIn("Action: Finish", prompt)
        self.assertIn("exactly 2 task items", prompt)
        self.assertIn("exactly 2 schedule times (0 through 1)", prompt)
        self.assertIn("This equals len(schedule)", prompt)
        self.assertIn("your output must contain exactly 2 items, not 4", prompt)
        self.assertIn('{"HH:MM":"<English skill invocation>"}', prompt)
        self.assertIn("strictly increasing", prompt)
        self.assertIn("schedule time strictly later than T", prompt)
        self.assertIn('"hr": [tasks]', prompt)
        self.assertNotIn("Do not include a time field", prompt)
        self.assertNotIn("forbidden_slot_indices", prompt)
        self.assertNotIn("allowed_slot_indices", prompt)
        self.assertNotIn("TASK_FILE_READY", prompt)

    def test_constraints_use_current_skill_grammar(self) -> None:
        prompt = format_task_generation_constraints(
            CONSTRAINTS_TEMPLATE,
            roles=("hr",),
            tasks_per_role=2,
        )
        self.assertNotIn("reply to email", prompt)
        self.assertIn("open the Exchange mailbox, send email,", prompt)
        self.assertIn("min_words: 400", prompt)
        self.assertIn("from 300 to 800", prompt)
        self.assertIn("from 500 to 800", prompt)
        self.assertIn("at least four numbered ops", prompt)
        self.assertIn("use create file to create a file", prompt)
        self.assertIn(".docx", prompt)
        self.assertIn("download", prompt)
        self.assertIn("opencode run", prompt)

    def test_constraints_treat_skill_catalog_as_format_only(self) -> None:
        prompt = format_task_generation_constraints(
            CONSTRAINTS_TEMPLATE,
            roles=("hr",),
            tasks_per_role=2,
        )
        self.assertIn("FORMAT reference only", prompt)
        self.assertIn("Do not copy the catalog's array order", prompt)
        self.assertIn("Do not copy task content from the catalog", prompt)
        self.assertIn("Format illustration only", prompt)
        self.assertIn("Avoid long runs of the same skill", prompt)
        self.assertNotIn("Mix skills across the day", prompt)
        self.assertNotIn("alternate skills", prompt)
        self.assertNotIn("Adjacent tasks must use different skills", prompt)
        self.assertNotIn("at most twice in a row", prompt)

    def test_generation_payload_strips_skill_examples(self) -> None:
        catalog = {
            "domain": {"company": "lab"},
            "skill_templates": {
                "exchange-use": {
                    "name": "exchange-use",
                    "example": "opencode run leftover",
                    "actions": [{"name": "reply", "example": "Use reply to email"}],
                }
            },
            "roles": {
                "hr": {
                    "role": "hr",
                    "skills": ["exchange-use"],
                    "env": [],
                    "duties": "",
                }
            },
        }
        payload = assemble_generation_payload(
            role="hr",
            task_count=1,
            schedule=["09:00"],
            catalog=catalog,
        )
        skill = payload["skills"][0]
        self.assertNotIn("example", skill)
        self.assertNotIn("example", skill["actions"][0])
        self.assertEqual(skill["actions"][0]["name"], "reply")
        self.assertIn("FORMAT ONLY", skill["catalog_use"])
        self.assertEqual(payload["skill_catalog_contract"]["reference"], "format")

    def test_live_payload_has_grammar_templates_without_examples(self) -> None:
        payload = assemble_generation_payload(
            role="hr",
            task_count=2,
            schedule=["09:07", "10:13"],
        )
        by_name = {item.get("name"): item for item in payload["skills"]}
        for skill in payload["skills"]:
            self.assertNotIn("example", skill)
            for action in skill.get("actions") or []:
                if isinstance(action, dict):
                    self.assertNotIn("example", action)
        self.assertIn(
            "log in to the Odoo system",
            by_name["odoo-use"]["template"],
        )
        self.assertNotIn("playwright-browser and odoo-use", by_name["odoo-use"]["template"])
        self.assertIn("then execute:", by_name["playwright-browser"]["template"])
        self.assertIn("create file", [action["name"] for action in by_name["smb-access"]["actions"]])
        send = next(item for item in by_name["exchange-use"]["actions"] if item["name"] == "send email")
        self.assertEqual(send["required"], ["recipient", "subject", "min_words"])
        self.assertIn("body", send["optional"])
        create = next(item for item in by_name["smb-access"]["actions"] if item["name"] == "create file")
        self.assertEqual(create["required"], ["path", "min_words", "topic"])
        download = next(item for item in by_name["smb-access"]["actions"] if item["name"] == "download")
        self.assertEqual(download["required"], ["path"])
        self.assertIn(".docx", " ".join(by_name["smb-access"]["rules"]))
        post = next(item for item in by_name["odoo-use"]["actions"] if item["name"] == "post message")
        self.assertEqual(post["required"], ["min_words"])
        self.assertIn("ftp-use", by_name)
        self.assertIn("connect to the FTPS server", by_name["ftp-use"]["template"])
        upload = next(item for item in by_name["ftp-use"]["actions"] if item["name"] == "upload")
        self.assertEqual(upload["required"], ["path", "min_words", "topic"])
        env_text = " ".join(payload["context"]["env"])
        self.assertIn("/Company_Data/HR-Private", env_text)
        self.assertIn("FTP task paths: /hr", env_text)

    def test_react_user_payload_contains_domain_skills_and_backward(self) -> None:
        payload = assemble_generation_payload(
            role="hr",
            task_count=2,
            schedule=["09:07", "10:13"],
            backward=[{"from": ["manager"], "to": ["hr"], "time": "09:17", "task": "send mail"}],
            domain_fallback="DOMAIN_BLOCK",
        )
        self.assertEqual(payload["role"], "hr")
        self.assertEqual(payload["task_count"], 2)
        self.assertEqual(payload["schedule"], ["09:07", "10:13"])
        self.assertNotIn("schedule_length", payload)
        self.assertNotIn("schedule", payload["context"])
        self.assertNotIn("backward", payload["context"])
        self.assertEqual(payload["backward"], [{"09:17": "send mail"}])
        self.assertNotIn("from", payload["backward"][0])
        self.assertNotIn("is_load", json.dumps(payload))
        self.assertTrue(payload["skills"])
        system, user = build_react_generation_messages(
            constraints_template="SYSTEM_RULES",
            payload=payload,
        )
        self.assertEqual(system, "SYSTEM_RULES")
        self.assertIn('"task_count": 2', user)
        self.assertIn('"schedule":', user)
        self.assertNotIn('"schedule_length"', user)
        self.assertIn('len("hr") == task_count == len(schedule) == 2', user)
        self.assertIn("backward", user)
        self.assertIn('"09:17": "send mail"', user)
        self.assertIn("Do not add is_load", user)
        self.assertIn("schedule time strictly later", user)
        self.assertNotIn("Do not output time fields", user)
        self.assertNotIn("forbidden_slot_indices", user)
        self.assertNotIn("allowed_slot_indices", user)
        self.assertIn("invocation-format catalog only", user)
        self.assertIn("Do not follow its order", user)
        self.assertIn("Do not copy its content", user)
        self.assertIn("Avoid long runs of the same skill", user)
        self.assertEqual(payload["skill_catalog_contract"]["reference"], "format")

    def test_build_role_task_prompt_keeps_english_contract(self) -> None:
        prompt = build_role_task_prompt(
            "DOMAIN_BLOCK",
            CONSTRAINTS_TEMPLATE,
            tasks_per_role=2,
            roles=("hr",),
            dependency_context="BACKWARD_BLOCK",
        )
        self.assertIn("DOMAIN_BLOCK", prompt)
        self.assertIn("BACKWARD_BLOCK", prompt)
        self.assertIn("Action: Finish", prompt)
        self.assertIn("English", prompt)

    def test_extract_react_finish_json_from_thought_action(self) -> None:
        text = (
            "Thought: keep independent work first.\n"
            "Action: Finish\n"
            '{"hr":[{"09:01":"view inbox"}]}'
        )
        self.assertEqual(extract_react_finish_json(text), {"hr": [{"09:01": "view inbox"}]})

    def test_extract_react_finish_json_strips_fences_and_trailing_comma(self) -> None:
        text = 'Action: Finish\n```json\n{"hr":[{"09:01":"a"},],}\n```'
        parsed = extract_react_finish_json(text)
        self.assertEqual(parsed, {"hr": [{"09:01": "a"}]})


class RuntimeConfigGeneratorFeasibilityTests(unittest.TestCase):
    def test_load_raises_when_tasks_exceed_workday_feasible_count(self) -> None:
        from commander.runtime_config import load_runtime_config

        base_path = Path(__file__).resolve().parent.parent / "commander" / "config.json"
        data = json.loads(base_path.read_text(encoding="utf-8"))
        data["generator"]["time_model"]["tasks_per_role"] = 100
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                load_runtime_config(cfg_path)
        self.assertIn("each role can have at most", str(ctx.exception))

    def test_load_raises_when_min_internal_below_floor(self) -> None:
        from commander.runtime_config import MIN_INTERNAL_MINUTES, load_runtime_config

        base_path = Path(__file__).resolve().parent.parent / "commander" / "config.json"
        data = json.loads(base_path.read_text(encoding="utf-8"))
        data["generator"]["min_internal"] = MIN_INTERNAL_MINUTES - 1
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                load_runtime_config(cfg_path)
        self.assertIn("min_internal", str(ctx.exception))

    def test_load_raises_when_dispatch_client_timeout_is_too_short(self) -> None:
        from commander.runtime_config import load_runtime_config

        base_path = Path(__file__).resolve().parent.parent / "commander" / "config.json"
        data = json.loads(base_path.read_text(encoding="utf-8"))
        data["dispatch"]["soldier_timeout_seconds"] = 120.0
        data["dispatch"]["client_timeout_seconds"] = 30
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                load_runtime_config(cfg_path)
        self.assertIn("client_timeout_seconds", str(ctx.exception))

    def test_load_reads_worker_threads(self) -> None:
        from commander.runtime_config import get_server_config, load_runtime_config

        base_path = Path(__file__).resolve().parent.parent / "commander" / "config.json"
        data = json.loads(base_path.read_text(encoding="utf-8"))
        data["server"]["worker_threads"] = 6
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            loaded = load_runtime_config(cfg_path)
        self.assertEqual(get_server_config(loaded)["worker_threads"], 6)

    def test_get_generator_config_ignores_leftover_api_key(self) -> None:
        from commander.runtime_config import get_generator_config, load_runtime_config

        base_path = Path(__file__).resolve().parent.parent / "commander" / "config.json"
        data = json.loads(base_path.read_text(encoding="utf-8"))
        data["generator"]["api_key"] = "leftover-must-be-ignored"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            loaded = load_runtime_config(cfg_path)
        generator = get_generator_config(loaded)
        self.assertNotIn("api_key", generator)


class FakeAgentClient(AgentRequestABC):
    def __init__(
        self,
        *,
        response: AgentResponse | None = None,
        responses: list[AgentResponse] | None = None,
        side_effect: Exception | None = None,
        on_request: Callable[[int, str], None] | None = None,
    ) -> None:
        self._response = response
        self._responses = list(responses) if responses is not None else None
        self._side_effect = side_effect
        self._on_request = on_request
        self.prompts: list[str] = []
        self.response_formats: list[object] = []

    @property
    def provider_name(self) -> str:
        return "fake"

    @property
    def model(self) -> str:
        return "fake-model"

    @property
    def request_timeout_seconds(self) -> int:
        return 60

    def request_completion(
        self,
        prompt: str = "",
        *,
        messages: list[dict[str, str]] | None = None,
        response_format: dict[str, object] | None = None,
    ) -> AgentResponse:
        text = prompt
        if messages:
            text = "\n".join(str(item.get("content", "")) for item in messages)
        self.prompts.append(text)
        self.response_formats.append(response_format)
        if self._on_request is not None:
            self._on_request(len(self.prompts), prompt)
        if self._side_effect is not None:
            raise self._side_effect
        if self._responses is not None:
            if not self._responses:
                raise AssertionError("No fake responses left")
            return self._responses.pop(0)
        assert self._response is not None
        return self._response


class RoleTaskGenerationTests(unittest.TestCase):
    def _valid_response(
        self,
        role: str = "hr",
        task: str = "approve onboarding",
        *,
        time: str = "09:01",
        finish_reason: str | None = None,
    ) -> AgentResponse:
        body = json.dumps({role: [{time: task}]}, ensure_ascii=False)
        response_text = f"Thought: plan\nAction: Finish\n{body}"
        return AgentResponse(
            model="deepseek-chat",
            response_text=response_text,
            status_code=200,
            elapsed_seconds=1.25,
            raw_response_text=response_text,
            finish_reason=finish_reason,
        )

    def _schedule(self, *times: str):
        def builder(_role: str, count: int) -> list[str]:
            values = list(times) if times else ["09:01"]
            if len(values) < count:
                values.extend(f"09:{index:02d}" for index in range(2, count + 1))
            return values[:count]

        return builder

    def _saved_task(self, task: str, *, time: str = "09:01") -> dict[str, object]:
        return {
            "time": time,
            "is_load": False,
            "task": task,
            "task_id": "aabbccddeeff0011",
            "status": "planned",
            "issued_at": "",
            "expiry_time": "",
            "completed_at": "",
            "report_message": "",
            "exit_code": None,
        }

    def test_generate_role_tasks_promotes_final_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template\nrole tasks", encoding="utf-8")
            statuses: list[str] = []

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr",),
                tasks_per_role=1,
                max_attempts=1,
                schedule_builder=self._schedule("09:01"),
                agent_client=FakeAgentClient(response=self._valid_response()),
                emit_status=statuses.append,
            )

            self.assertTrue(result.success)
            self.assertEqual(result.output_file, final_file)
            self.assertTrue(final_file.exists())
            self.assertFalse(final_file.with_name("tasks_04-21.candidate.json").exists())
            saved = json.loads(final_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["hr"][0]["task"], "approve onboarding")
            response_logs = list((logs_dir / f"agent_responses_{date.today().isoformat()}").glob("hr_*_interactive.log"))
            self.assertEqual(len(response_logs), 1)
            response_log_text = response_logs[0].read_text(encoding="utf-8")
            self.assertIn("provider: fake", response_log_text)
            self.assertIn("model: fake-model", response_log_text)
            self.assertIn("base_url:", response_log_text)
            self.assertIn("role: hr", response_log_text)
            self.assertIn("note: interactive", response_log_text)
            self.assertIn("--- RESPONSE_TEXT ---", response_log_text)
            self.assertNotIn("--- PROMPT_TEXT ---", response_log_text)
            self.assertTrue(any("Successfully generated unified tasks" in item for item in statuses))
            self.assertTrue(
                any(
                    item.startswith("LLM provider=fake") and "model=fake-model" in item
                    for item in statuses
                )
            )

    def test_generate_role_tasks_uses_realized_schedule_length(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template\nrole tasks", encoding="utf-8")
            schedule = ["09:01", "09:17", "10:03"]
            body = json.dumps(
                {"hr": [{time: f"task-{index}"} for index, time in enumerate(schedule)]},
                ensure_ascii=False,
            )
            client = FakeAgentClient(
                response=AgentResponse(
                    model="deepseek-chat",
                    response_text=f"Thought: plan\nAction: Finish\n{body}",
                    status_code=200,
                    elapsed_seconds=1.0,
                    raw_response_text=body,
                    finish_reason="stop",
                )
            )

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr",),
                tasks_per_role=9,
                max_attempts=1,
                schedule_builder=lambda _role, _count: schedule,
                agent_client=client,
                emit_status=lambda _message: None,
            )

            self.assertTrue(result.success)
            saved = json.loads(final_file.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["hr"]), 3)
            self.assertEqual([item["time"] for item in saved["hr"]], schedule)
            self.assertFalse(saved["hr"][0]["is_load"])
            prompt = client.prompts[0]
            self.assertIn("Generate exactly 3 English task bodies", prompt)
            self.assertIn('"task_count": 3', prompt)
            self.assertIn('"schedule":', prompt)
            self.assertNotIn('"schedule_length"', prompt)
            self.assertIn("exactly 3 task items", prompt)
            self.assertIn('len("hr") == task_count == len(schedule) == 3', prompt)

    def test_generate_role_tasks_merges_single_role_responses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template\nrole tasks", encoding="utf-8")
            client = FakeAgentClient(
                responses=[
                    self._valid_response("hr", "approve onboarding"),
                    self._valid_response("programmer", "review code"),
                ]
            )

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr", "programmer"),
                tasks_per_role=1,
                max_attempts=1,
                schedule_builder=self._schedule("09:01"),
                agent_client=client,
                emit_status=lambda message: None,
            )

            self.assertTrue(result.success)
            saved = json.loads(final_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["hr"][0]["task"], "approve onboarding")
            self.assertEqual(saved["programmer"][0]["task"], "review code")
            self.assertEqual(len(client.prompts), 2)
            self.assertIn('"hr": [tasks]', client.prompts[0])
            self.assertNotIn('"programmer": [tasks]', client.prompts[0])
            self.assertIn('"programmer": [tasks]', client.prompts[1])
            self.assertNotIn('"accountancy": [tasks]', client.prompts[1])

    def test_generate_role_tasks_persists_each_role_before_next_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template\nrole tasks", encoding="utf-8")

            def on_request(index: int, _prompt: str) -> None:
                if index != 2:
                    return
                self.assertTrue(final_file.exists())
                saved = json.loads(final_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["hr"][0]["task"], "approve onboarding")
                self.assertNotIn("programmer", saved)

            client = FakeAgentClient(
                responses=[
                    self._valid_response("hr", "approve onboarding", time="09:01"),
                    self._valid_response("programmer", "review code", time="09:01"),
                ],
                on_request=on_request,
            )

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr", "programmer"),
                tasks_per_role=1,
                max_attempts=1,
                schedule_builder=self._schedule("09:01"),
                agent_client=client,
                emit_status=lambda message: None,
            )

            self.assertTrue(result.success)

    def test_generate_role_tasks_skips_completed_roles_on_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            final_file.parent.mkdir(parents=True, exist_ok=True)
            final_file.write_text(
                json.dumps({"hr": [self._saved_task("approve onboarding", time="09:01")]}, ensure_ascii=False),
                encoding="utf-8",
            )
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template\nrole tasks", encoding="utf-8")
            client = FakeAgentClient(
                responses=[self._valid_response("programmer", "review code", time="09:01")]
            )

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr", "programmer"),
                tasks_per_role=1,
                max_attempts=1,
                schedule_builder=self._schedule("09:01"),
                agent_client=client,
                emit_status=lambda message: None,
            )

            self.assertTrue(result.success)
            self.assertEqual(len(client.prompts), 1)
            saved = json.loads(final_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["hr"][0]["task"], "approve onboarding")
            self.assertEqual(saved["programmer"][0]["task"], "review code")

    def test_generate_role_tasks_injects_related_context_from_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            final_file.parent.mkdir(parents=True, exist_ok=True)
            final_file.write_text(
                json.dumps(
                    {
                        "hr": [
                            self._saved_task(
                                "Use the exchange-use skill to send email, {recipient: manager@ndrtest.local, subject: onboarding process}",
                                time="10:01",
                            )
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template\nrole tasks", encoding="utf-8")
            client = FakeAgentClient(
                responses=[
                    self._valid_response(
                        "manager",
                        "Use the exchange-use skill to view email from hr@ndrtest.local",
                        time="09:01",
                    )
                ]
            )

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr", "manager"),
                tasks_per_role=1,
                max_attempts=1,
                schedule_builder=self._schedule("09:01"),
                agent_client=client,
                emit_status=lambda message: None,
            )
            self.assertIn('"backward"', client.prompts[0])
            self.assertIn('"10:01"', client.prompts[0])
            self.assertIn("manager@ndrtest.local", client.prompts[0])
            self.assertNotIn('"from"', client.prompts[0])
            self.assertNotIn('"forbidden_slot_indices"', client.prompts[0])
            self.assertNotIn('"allowed_slot_indices"', client.prompts[0])
            self.assertEqual(len(client.prompts), 1)

    def test_generate_role_tasks_ignores_file_based_dependency_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            final_file.parent.mkdir(parents=True, exist_ok=True)
            final_file.write_text(
                json.dumps(
                    {
                        "hr": [
                            self._saved_task(
                                r"use smb-access skill to copy handoff.txt into \\fileserver\company_data\management",
                                time="10:01",
                            )
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template\nrole tasks", encoding="utf-8")
            client = FakeAgentClient(
                responses=[self._valid_response("manager", "review backlog", time="09:01")]
            )

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr", "manager"),
                tasks_per_role=1,
                max_attempts=1,
                schedule_builder=self._schedule("09:01"),
                agent_client=client,
                emit_status=lambda message: None,
            )
            self.assertNotIn("Related dependency facts (for inferring implicit relationships and ordering only):", client.prompts[0])
            self.assertTrue(result.success)
            self.assertEqual(len(client.prompts), 1)
            self.assertNotIn("Use today's tasks for other roles as a reference:", client.prompts[0])

    def test_generate_role_tasks_falls_back_when_dependency_provider_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            final_file.parent.mkdir(parents=True, exist_ok=True)
            final_file.write_text(
                json.dumps({"hr": [self._saved_task("approve onboarding", time="09:01")]}, ensure_ascii=False),
                encoding="utf-8",
            )
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template\nrole tasks", encoding="utf-8")
            client = FakeAgentClient(
                responses=[self._valid_response("manager", "review backlog", time="09:01")]
            )

            with mock.patch.object(role_task_generation, "_load_dependency_provider", return_value=(None, None)):
                result = role_task_generation.generate_role_tasks(
                    source="generate_role_task",
                    final_file=final_file,
                    logs_dir=logs_dir,
                    domain_resource_path=domain_resource_path,
                    constraints_resource_path=CONSTRAINTS_PATH,
                    roles=("hr", "manager"),
                    tasks_per_role=1,
                    max_attempts=1,
                    schedule_builder=self._schedule("09:01"),
                    agent_client=client,
                    emit_status=lambda message: None,
                )
            self.assertNotIn("Related dependency facts (for inferring implicit relationships and ordering only):", client.prompts[0])
            self.assertTrue(result.success)
            self.assertEqual(len(client.prompts), 1)
            self.assertNotIn("Use today's tasks for other roles as a reference:", client.prompts[0])

    def test_generate_role_tasks_retries_illegal_cross_role_time_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            final_file.parent.mkdir(parents=True, exist_ok=True)
            final_file.write_text(
                json.dumps(
                    {
                        "hr": [
                            self._saved_task(
                                "Use the exchange-use skill to send email, {recipient: manager@ndrtest.local, subject: onboarding process}",
                                time="10:01",
                            )
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template\nrole tasks", encoding="utf-8")
            client = FakeAgentClient(
                responses=[
                    self._valid_response(
                        "manager",
                        "Use the exchange-use skill to view email from hr@ndrtest.local",
                    ),
                    self._valid_response("manager", "review backlog"),
                ]
            )

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr", "manager"),
                tasks_per_role=1,
                max_attempts=2,
                schedule_builder=self._schedule("09:01"),
                agent_client=client,
                emit_status=lambda message: None,
            )

            self.assertTrue(result.success)
            self.assertEqual(result.stats["quality_fail"], 1)
            self.assertEqual(len(client.prompts), 2)
            self.assertIn("later schedule time", client.prompts[1])
            self.assertNotIn("forbidden_slot_indices", client.prompts[1])
            saved = json.loads(final_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["manager"][0]["time"], "09:01")
            self.assertEqual(saved["manager"][0]["task"], "review backlog")

    def test_generate_role_tasks_writes_one_interactive_log_per_interaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template", encoding="utf-8")

            def on_request(_index: int, _prompt: str) -> None:
                response_dir = logs_dir / f"agent_responses_{date.today().isoformat()}"
                self.assertFalse(response_dir.exists() and any(response_dir.glob("*")))

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr",),
                tasks_per_role=1,
                max_attempts=1,
                schedule_builder=self._schedule("09:01"),
                agent_client=FakeAgentClient(response=self._valid_response(), on_request=on_request),
                emit_status=lambda message: None,
            )

            self.assertTrue(result.success)
            self.assertFalse(any(logs_dir.glob("agent_output_*.log")))
            response_logs = list((logs_dir / f"agent_responses_{date.today().isoformat()}").glob("hr_*_interactive.log"))
            self.assertEqual(len(response_logs), 1)
            self.assertIn("request_state: finished", response_logs[0].read_text(encoding="utf-8"))

    def test_generate_role_tasks_adds_retry_feedback_after_count_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template", encoding="utf-8")
            bad_text = json.dumps(
                {
                    "hr": [
                        {"09:01": "first"},
                        {"09:17": "second"},
                    ]
                },
                ensure_ascii=False,
            )
            bad_response = AgentResponse(
                model="deepseek-chat",
                response_text=bad_text,
                status_code=200,
                elapsed_seconds=1.0,
                raw_response_text=bad_text,
                finish_reason="stop",
            )
            client = FakeAgentClient(
                responses=[bad_response, self._valid_response("hr", "approve onboarding")]
            )

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr",),
                tasks_per_role=1,
                max_attempts=2,
                schedule_builder=self._schedule("09:01"),
                agent_client=client,
                emit_status=lambda message: None,
            )

            self.assertTrue(result.success)
            self.assertEqual(result.stats["schema_fail"], 1)
            self.assertEqual(len(client.prompts), 2)
            self.assertIn("The previous output failed validation", client.prompts[1])
            self.assertIn("Failure reason:", client.prompts[1])
            self.assertIn("Required change:", client.prompts[1])
            self.assertIn("does not match schedule", client.prompts[1])
            self.assertIn("list length is 1", client.prompts[1])
            self.assertIn("Use every schedule time exactly once", client.prompts[1])
            self.assertIn("FORMAT ONLY", client.prompts[1])
            self.assertIn("Avoid long runs of the same skill", client.prompts[1])
            self.assertNotIn("Do not walk skills[]", client.prompts[1])
            self.assertEqual(client.response_formats[1], {"type": "json_object"})

    def test_generate_role_tasks_adds_retry_feedback_after_empty_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template", encoding="utf-8")
            empty_text = json.dumps({"hr": [{"09:01": ""}]}, ensure_ascii=False)
            empty_response = AgentResponse(
                model="deepseek-chat",
                response_text=empty_text,
                status_code=200,
                elapsed_seconds=1.0,
                raw_response_text=empty_text,
                finish_reason="stop",
            )
            client = FakeAgentClient(
                responses=[empty_response, self._valid_response("hr", "approve onboarding")]
            )

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr",),
                tasks_per_role=1,
                max_attempts=2,
                schedule_builder=self._schedule("09:01"),
                agent_client=client,
                emit_status=lambda message: None,
            )

            self.assertTrue(result.success)
            self.assertEqual(result.stats["schema_fail"], 1)
            self.assertEqual(len(client.prompts), 2)
            self.assertIn("Failure reason:", client.prompts[1])
            self.assertIn("Required change:", client.prompts[1])
            self.assertIn("has empty task", client.prompts[1])
            self.assertIn("Fill the 09:01 item", client.prompts[1])

    def test_generate_role_tasks_keeps_matching_schedule_time_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template", encoding="utf-8")
            body = json.dumps(
                {"hr": [{"14:01": "do work"}]},
                ensure_ascii=False,
            )
            response = AgentResponse(
                model="deepseek-chat",
                response_text=f"Thought: afternoon slot\nAction: Finish\n{body}",
                status_code=200,
                elapsed_seconds=1.0,
                raw_response_text=body,
                finish_reason="stop",
            )
            client = FakeAgentClient(response=response)

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr",),
                tasks_per_role=1,
                max_attempts=1,
                schedule_builder=self._schedule("14:01"),
                agent_client=client,
                emit_status=lambda message: None,
            )

            self.assertTrue(result.success)
            self.assertEqual(len(client.prompts), 1)
            saved = json.loads(final_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["hr"][0]["time"], "14:01")
            self.assertEqual(saved["hr"][0]["task"], "do work")
            self.assertFalse(saved["hr"][0]["is_load"])
            self.assertEqual(saved["hr"][0]["status"], "planned")

    def test_generate_role_tasks_rejects_invented_time_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template", encoding="utf-8")
            body = json.dumps(
                {"hr": [{"15:00": "do work"}]},
                ensure_ascii=False,
            )
            response = AgentResponse(
                model="deepseek-chat",
                response_text=f"Thought: ignore lunch\nAction: Finish\n{body}",
                status_code=200,
                elapsed_seconds=1.0,
                raw_response_text=body,
                finish_reason="stop",
            )
            client = FakeAgentClient(response=response)

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr",),
                tasks_per_role=1,
                max_attempts=1,
                schedule_builder=self._schedule("14:01"),
                agent_client=client,
                emit_status=lambda message: None,
            )

            self.assertFalse(result.success)
            self.assertEqual(result.stats["schema_fail"], 1)
            self.assertIn("Invented times", result.failure_reason or "")
            self.assertIn("Do not invent timestamps", result.failure_reason or "")
            self.assertFalse(final_file.exists())

    def test_generate_role_tasks_accepts_unsorted_keys_and_persists_increasing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template", encoding="utf-8")
            schedule = ["09:01", "09:17", "10:03"]
            body = json.dumps(
                {
                    "hr": [
                        {"10:03": "third"},
                        {"09:01": "first"},
                        {"09:17": "second"},
                    ]
                },
                ensure_ascii=False,
            )
            client = FakeAgentClient(
                response=AgentResponse(
                    model="deepseek-chat",
                    response_text=f"Thought: shuffled\nAction: Finish\n{body}",
                    status_code=200,
                    elapsed_seconds=1.0,
                    raw_response_text=body,
                    finish_reason="stop",
                )
            )

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr",),
                tasks_per_role=3,
                max_attempts=1,
                schedule_builder=lambda _role, _count: schedule,
                agent_client=client,
                emit_status=lambda message: None,
            )

            self.assertTrue(result.success)
            saved = json.loads(final_file.read_text(encoding="utf-8"))
            self.assertEqual([item["time"] for item in saved["hr"]], schedule)
            self.assertEqual([item["task"] for item in saved["hr"]], ["first", "second", "third"])

    def test_generate_role_tasks_classifies_parse_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template", encoding="utf-8")

            bad_response = AgentResponse(
                model="deepseek-chat",
                response_text="not json output",
                status_code=200,
                elapsed_seconds=0.8,
                raw_response_text="{}",
            )
            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr",),
                tasks_per_role=1,
                max_attempts=1,
                schedule_builder=self._schedule("09:01"),
                agent_client=FakeAgentClient(response=bad_response),
                emit_status=lambda message: None,
            )

            self.assertFalse(result.success)
            self.assertEqual(result.stats["parse_fail"], 1)
            self.assertIn("did not contain a valid JSON object", result.failure_reason or "")
            self.assertIn("Failure reason:", result.failure_reason or "")
            self.assertIn("Required change:", result.failure_reason or "")
            self.assertIn("list of 1 objects", result.failure_reason or "")
            self.assertFalse(final_file.exists())

    def test_generate_role_tasks_classifies_truncated_response(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template", encoding="utf-8")

            truncated_response = AgentResponse(
                model="deepseek-chat",
                response_text=(
                    "```json\n"
                    "{\n"
                    '    "hr": [\n'
                    '        {"time": "09:07", "is_load": false, "task": "View email"}\n'
                ),
                status_code=200,
                elapsed_seconds=0.8,
                raw_response_text="{}",
                finish_reason="length",
            )
            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr",),
                tasks_per_role=1,
                max_attempts=1,
                schedule_builder=self._schedule("09:01"),
                agent_client=FakeAgentClient(response=truncated_response),
                emit_status=lambda message: None,
            )

            self.assertFalse(result.success)
            self.assertEqual(result.stats["parse_fail"], 1)
            self.assertIn(
                "Model response for role 'hr' was truncated by provider (finish_reason=length)",
                result.failure_reason or "",
            )
            self.assertIn("Failure reason:", result.failure_reason or "")
            self.assertIn("Required change:", result.failure_reason or "")
            self.assertIn("exactly 1 items", result.failure_reason or "")
            self.assertFalse(final_file.exists())
            self.assertFalse(final_file.with_name("tasks_04-21.candidate.json").exists())

    def test_generate_role_tasks_classifies_api_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / "logs"
            final_file = root / "role_task" / "tasks_04-21.json"
            domain_resource_path = root / "domain_resource.md"
            domain_resource_path.write_text("# template", encoding="utf-8")

            result = role_task_generation.generate_role_tasks(
                source="generate_role_task",
                final_file=final_file,
                logs_dir=logs_dir,
                domain_resource_path=domain_resource_path,
                constraints_resource_path=CONSTRAINTS_PATH,
                roles=("hr",),
                tasks_per_role=1,
                max_attempts=1,
                schedule_builder=self._schedule("09:01"),
                agent_client=FakeAgentClient(
                    side_effect=AgentTimeoutError(
                        "timeout",
                        response_text="gateway timeout",
                        elapsed_seconds=2.5,
                    )
                ),
                emit_status=lambda message: None,
            )

            self.assertFalse(result.success)
            self.assertEqual(result.stats["api_timeout"], 1)
            self.assertEqual(result.failure_reason, "Role 'hr' request timed out: timeout")


class RoleTaskFileServiceTests(unittest.TestCase):
    def test_generate_failure_returns_false_without_process_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir()
            logs_dir = root / "logs"
            domain = root / "domain.md"
            domain.write_text("# x", encoding="utf-8")
            constraints = root / "constraints.md"
            constraints.write_text(CONSTRAINTS_TEMPLATE, encoding="utf-8")
            role_file = data_dir / "tasks_01-01.json"
            service = RoleTaskFileService(
                data_dir,
                ("hr",),
                tasks_per_role=1,
                max_attempts=1,
                agent_client=FakeAgentClient(
                    response=AgentResponse(
                        model="m",
                        response_text="{}",
                        status_code=200,
                        elapsed_seconds=1.0,
                        raw_response_text="{}",
                    )
                ),
                domain_resource_file=domain,
                constraints_resource_file=constraints,
                logs_dir=logs_dir,
            )
            failed = RoleTaskGenerationResult(
                False, None, "quality", {"quality_fail": 1}
            )
            with mock.patch(
                "commander.role_file_service.generate_role_tasks", return_value=failed
            ) as mock_gen:
                with mock.patch("os._exit", side_effect=AssertionError("os._exit must not be called")):
                    ok = service.generate_role_tasks(role_file)
            self.assertFalse(ok)
            mock_gen.assert_called_once()

    def test_ensure_writes_statistics_from_ready_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir()
            logs_dir = root / "logs"
            domain = root / "domain.md"
            domain.write_text("# x", encoding="utf-8")
            constraints = root / "constraints.md"
            constraints.write_text(CONSTRAINTS_TEMPLATE, encoding="utf-8")
            role_file = data_dir / "tasks_01-01.json"
            role_file.write_text(
                json.dumps(
                    {
                        "hr": [
                            {
                                "time": "09:14",
                                "is_load": False,
                                "task": "a",
                                "task_id": "abc",
                                "status": "waiting",
                            },
                            {
                                "time": "15:02",
                                "is_load": False,
                                "task": "b",
                                "task_id": "def",
                                "status": "planned",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            stat_dir = root / "stat"
            service = RoleTaskFileService(
                data_dir,
                ("hr",),
                tasks_per_role=2,
                max_attempts=1,
                agent_client=FakeAgentClient(
                    response=AgentResponse(
                        model="m",
                        response_text="{}",
                        status_code=200,
                        elapsed_seconds=1.0,
                        raw_response_text="{}",
                    )
                ),
                domain_resource_file=domain,
                constraints_resource_file=constraints,
                logs_dir=logs_dir,
                statistic_output_dir=stat_dir,
            )
            self.assertTrue(service.ensure_role_file(role_file))
            self.assertTrue((stat_dir / "role_schedule_30min.png").is_file())
            payload = json.loads((stat_dir / "role_schedule_times.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["roles"]["hr"]["half_hour"]["09:00"], 0)
            self.assertEqual(payload["roles"]["hr"]["count"], 2)


class CommanderParserTests(unittest.TestCase):
    def test_parser_accepts_statistic_flag(self) -> None:
        import subprocess

        repo = Path(__file__).resolve().parent.parent
        result = subprocess.run(
            [sys.executable, str(repo / "commander" / "commander.py"), "--help"],
            cwd=str(repo / "commander"),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--statistic", result.stdout)
        self.assertIn("--output-dir", result.stdout)
        self.assertIn("--base-time", result.stdout)
        self.assertIn("--wait-next-day", result.stdout)

    def test_parser_accepts_wait_next_day(self) -> None:
        from commander.commander import build_parser

        parser = build_parser()
        args = parser.parse_args(["--wait-next-day"])
        self.assertTrue(args.wait_next_day)
        self.assertFalse(parser.parse_args([]).wait_next_day)


class WaitNextDayTests(unittest.TestCase):
    def test_should_defer_task_day(self) -> None:
        from commander.commander import should_defer_task_day

        self.assertTrue(should_defer_task_day("2026-09-09", "2026-09-09"))
        self.assertFalse(should_defer_task_day("2026-09-09", "2026-09-10"))
        self.assertFalse(should_defer_task_day(None, "2026-09-09"))
        self.assertFalse(should_defer_task_day("", "2026-09-09"))

    def test_pin_deferred_task_day(self) -> None:
        from commander.commander import TaskScanner

        scanner = mock.Mock()
        scanner.wait_next_day = True
        scanner._active_task_date.return_value = "2026-09-09"
        TaskScanner.pin_deferred_task_day(scanner)
        self.assertEqual(scanner._deferred_task_date, "2026-09-09")

        scanner.wait_next_day = False
        scanner._deferred_task_date = None
        TaskScanner.pin_deferred_task_day(scanner)
        self.assertIsNone(scanner._deferred_task_date)

    def test_periodic_hook_skips_scan_while_deferred(self) -> None:
        from commander.commander import TaskScanner

        scanner = mock.Mock()
        scanner._deferred_task_date = "2026-09-09"
        scanner.sync_role_pointers_for_calendar_date.return_value = "2026-09-09"
        TaskScanner._default_periodic_hook(scanner)
        scanner.run_role_task_file_scan_pass.assert_not_called()

        scanner.sync_role_pointers_for_calendar_date.return_value = "2026-09-10"
        TaskScanner._default_periodic_hook(scanner)
        scanner.run_role_task_file_scan_pass.assert_called_once_with("2026-09-10")

    def test_maybe_ensure_skips_generation_while_deferred(self) -> None:
        from commander.commander import TaskScanner

        scanner = mock.Mock()
        scanner._deferred_task_date = "2026-09-09"
        scanner._active_task_date.return_value = "2026-09-09"
        scanner.generation_roles = ("hr",)
        TaskScanner._maybe_ensure_role_file(scanner)
        scanner._ensure_role_file.assert_not_called()

        scanner._active_task_date.return_value = "2026-09-10"
        scanner._get_role_task_file.return_value = Path("tasks_09-10.json")
        TaskScanner._maybe_ensure_role_file(scanner)
        scanner._ensure_role_file.assert_called_once_with(Path("tasks_09-10.json"))


if __name__ == "__main__":
    unittest.main()
