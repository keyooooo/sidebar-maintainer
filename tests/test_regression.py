#!/usr/bin/env python3
"""Regression tests for sidebar-maintainer."""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import cli  # noqa: E402
import common  # noqa: E402


class FakeWorkerClient:
    """Simulates Antigravity hub-2.41.1+: archiving a running worker cancels execution."""

    def __init__(self, app_data_dir: str) -> None:
        self.app_data_dir = app_data_dir
        self.calls: list[tuple[str, object]] = []
        self.archived = False
        self.deleted = False

    def create_conversation(self, prompt_text: str, model: str, title: str, tags=None):
        self.calls.append(("create", model))
        cid = "fake-worker-001"
        tdir = os.path.join(self.app_data_dir, "brain", cid, ".system_generated", "logs")
        os.makedirs(tdir, exist_ok=True)
        with open(os.path.join(tdir, "transcript.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"step_index": 0, "type": "USER_INPUT", "content": prompt_text}) + "\n")
        return {"conversation": {"id": cid}}

    def update_conversation(self, conversation_id: str, annotations: dict):
        self.calls.append(("update", annotations))
        if annotations.get("archived"):
            self.archived = True
        return {}

    def get_conversation(self, conversation_id: str):
        self.calls.append(("get", conversation_id))
        # Simulate hub-2.41.1: if archived before completion, never emit PLANNER_RESPONSE.
        if not self.archived:
            tpath = os.path.join(
                self.app_data_dir, "brain", conversation_id, ".system_generated", "logs", "transcript.jsonl"
            )
            with open(tpath, "a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "model": "gemini-4-hydrogen-low",
                            "content": '{"ok": true}',
                        }
                    )
                    + "\n"
                )
        return {"state": {"runState": "RUN_STATE_IDLE"}}

    def delete_conversation(self, conversation_id: str):
        self.calls.append(("delete", conversation_id))
        self.deleted = True
        return {}


class SidebarMaintainerRegressionTests(unittest.TestCase):
    def test_worker_does_not_archive_while_running_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake = FakeWorkerClient(tmpdir)
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": tmpdir}, clear=False):
                with mock.patch.object(common.time, "sleep", return_value=None):
                    reply, used_model = common.run_hydrogen_low_prompt(
                        fake, "test prompt", model="gemini-4-hydrogen-low", timeout_seconds=5
                    )
            self.assertEqual(reply, '{"ok": true}')
            self.assertEqual(used_model, "gemini-4-hydrogen-low")
            self.assertFalse(fake.archived, "Worker must not be archived before completion")
            self.assertTrue(fake.deleted, "Worker must be deleted in finally block")
            self.assertNotIn("update", [c[0] for c in fake.calls])

    def test_drain_queue_requeues_failed_jobs_up_to_limit_and_logs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {
                "PLUGIN_DATA": tmpdir,
                "ANTIGRAVITY_APP_DATA_DIR": tmpdir,
            }
            with mock.patch.dict(os.environ, env, clear=False):
                common.enqueue_pending_job({"conversation_id": "cid-fail", "mode": "initial"})

                # First 3 failures should re-enqueue; 4th failure exceeds MAX_QUEUE_RETRIES and stops.
                with mock.patch.object(cli, "process_conversation", side_effect=TimeoutError("boom")):
                    for expected_retry in range(1, cli.MAX_QUEUE_RETRIES + 2):
                        buf = io.StringIO()
                        with redirect_stdout(buf):
                            cli.cmd_drain_queue(argparse.Namespace())
                        out = json.loads(buf.getvalue())
                        self.assertEqual(out["drained"], 1)
                        res = out["results"][0]
                        self.assertEqual(res["status"], "error")
                        self.assertEqual(res["retry_count"], expected_retry)
                        expected_requeued = expected_retry <= cli.MAX_QUEUE_RETRIES
                        self.assertEqual(res["requeued"], expected_requeued)

                        with open(common.get_queue_path(), "r", encoding="utf-8") as f:
                            q = json.load(f)
                        if expected_requeued:
                            self.assertIn("cid-fail", q)
                            self.assertEqual(q["cid-fail"]["retry_count"], expected_retry)
                        else:
                            self.assertNotIn("cid-fail", q)

                # Verify errors were written to the plugin log file.
                with open(common.get_log_path(), "r", encoding="utf-8") as f:
                    log_text = f.read()
                self.assertIn("drain-queue error cid=cid-fail", log_text)


if __name__ == "__main__":
    unittest.main()
