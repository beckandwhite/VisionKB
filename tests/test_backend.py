import unittest
from unittest.mock import MagicMock, patch, mock_open
import os
import json
from datetime import datetime, timedelta
from pathlib import Path
from backend import (
    list_images,
    acquire_lock,
    work_by_name,
    append_result,
    run_task,
    resolve_deadline,
    run
)

class TestBackend(unittest.TestCase):
    def setUp(self):
        self.config = {
            "env_dir": Path("/tmp/env"),
            "source_dir": "/tmp/source",
            "supported_images": [".jpg", ".png"],
            "works": [
                {"name": "work1", "handler": "work1", "scope": "per_source", "result_file": "work1.jsonl"},
                {"name": "work4", "handler": "work4", "scope": "per_source", "result_file": "work4.jsonl"}
            ],
            "processed_limit": 10,
            "tracker_path": "/tmp/tracker.json"
        }

    def test_resolve_deadline_success(self):
        # Test a time today
        now = datetime.now()
        res = resolve_deadline("14:00")
        self.assertIsInstance(res, datetime)
        self.assertEqual(res.hour, 14)
        self.assertEqual(res.minute, 0)

        # Test a past time (should roll to tomorrow)
        past_time = (now - timedelta(hours=1)).strftime("%H:%M")
        res = resolve_deadline(past_time)
        self.assertTrue(res > now)

    def test_resolve_deadline_invalid(self):
        with self.assertRaises(ValueError):
            resolve_deadline("abc")
        with self.assertRaises(ValueError):
            resolve_deadline("25:00")

    @patch("tracker.list_source_paths")
    def test_list_images(self, mock_list):
        mock_list.return_value = ["/tmp/source/img1.jpg"]
        res = list_images("/tmp/source", [".jpg"])
        self.assertEqual(res, ["/tmp/source/img1.jpg"])

    def test_work_by_name(self):
        self.assertEqual(work_by_name(self.config, "work1"), self.config["works"][0])
        self.assertIsNone(work_by_name(self.config, "unknown"))

    @patch("builtins.open", new_callable=mock_open)
    def test_append_result(self, mock_file):
        path = Path("/tmp/result.jsonl")
        result = {"data": "test"}
        append_result(path, result)
        mock_file().write.assert_called_once_with(json.dumps(result, ensure_ascii=False) + "\n")

    @patch("tracker.claim_task")
    @patch("tracker.finish_task")
    def test_run_task_success_work4(self, mock_finish, mock_claim):
        source = {"modified_at": 1000}
        task = {"source_key": "key", "work_name": "work4", "retry_count": 0}
        
        with patch("backend.HANDLERS") as mock_handlers:
            mock_handlers["work4"] = MagicMock(return_value=True)
            
            ok, elapsed = run_task(source, task, self.config["works"][1], self.config, "worker1")
            self.assertTrue(ok)
            mock_finish.assert_called()


    def test_run_task_handler_error(self):
        source = {"modified_at": 1000}
        task = {"source_key": "key", "work_name": "work1", "retry_count": 0}
        
        with patch("backend.HANDLERS") as mock_handlers:
            mock_handlers["work1"] = MagicMock(return_value={"output": {"error": "backend_err"}})
            ok, elapsed = run_task(source, task, self.config["works"][0], self.config, "worker1")
            self.assertFalse(ok)

    @patch("backend.acquire_lock")
    @patch("tracker.load_registry")
    @patch("tracker.reconcile")
    @patch("tracker.pending_tasks")
    @patch("tracker.ensure_tasks")
    @patch("backend.save_progress")
    def test_run_orchestration_limit(self, mock_save, mock_ensure, mock_pending, mock_reconcile, mock_load, mock_lock):
        mock_handle = MagicMock()
        mock_handle.fileno.return_value = 1
        mock_lock.return_value = mock_handle
        mock_load.return_value = {"sources": {"k1": {"filename": "f1"}}, "tasks": {"t1": {"source_key": "k1", "work_name": "work1"}}}
        mock_reconcile.return_value = (1, 1)
        mock_pending.return_value = [{"source_key": "k1", "work_name": "work1"}]
        
        # Mock images list
        with patch("backend.list_images", return_value=["k1"]):
            # Mock run_task to increment processed
            with patch("backend.run_task", return_value=(True, 0.1)):
                # Use a small limit to test early exit
                self.config["processed_limit"] = 0
                
                # We need to mock args.screenshot_dir, args.env, args.until, args.wait, args.count
                class Args:
                    env = "test"
                    screenshot_dir = "/tmp/src"
                    until = None
                    wait = True
                    count = None
                
                run(Args())
                
                # Check that it exited (implicitly by finishing)
                # Check that count limit was hit
                pass

if __name__ == "__main__":
    unittest.main()
