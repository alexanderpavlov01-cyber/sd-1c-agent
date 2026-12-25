import multiprocessing
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import sd_worker
from sd_queue import Job, MAX_WORKERS, POLL_SECONDS, WorkQueue, serve


def hold_slot(started, release):
    started.set()
    if not release.wait(30):
        raise RuntimeError("Test worker timed out")


def simulate_job(root, job, logs):
    # Exercise the real child entry point without reading live credentials or calling an API.
    request = {"id": job.ticket, "request_type": {"name": "Инцидент"},
               "group": {"name": "Demo"}, "status": {"id": "1"}}
    card = {"raw_request": {"request": request}, "events": [], "errors": [],
            "coverage": {"conversation_pages": "complete", "details": "complete"}}
    config = {"author": "Agent", "closed": ["9"], "groups": ["Demo"]}
    api = Mock()
    api.get.return_value = {"notes": [], "list_info": {"has_more_rows": False}}
    client = {"export": Mock(return_value=card)}
    brief = ("Оценка ИИ — Вывод основан на проверенных данных.\n## Анализ\nПолучено уточнение.\n"
             "## Решение для специалиста\n- Проверить настройку.\n## Вопросы для уточнения\nУточнений нет.")
    with patch.object(sd_worker, "PROFILE", root / "dummy"), \
            patch.object(sd_worker, "STATE_DIR", root), patch.object(sd_worker, "ROOT", root), \
            patch.object(sd_worker, "profile", return_value={}), \
            patch.object(sd_worker, "connection", return_value=(api, 0, client, config)), \
            patch.object(sd_worker, "locate_codex", return_value="demo"), \
            patch.object(sd_worker, "collect_images", return_value={}), \
            patch.object(sd_worker, "run_analysis", side_effect=["draft", brief]), \
            patch.object(sd_worker, "publish_note", return_value={"status": "simulated"}) as post:
        sd_worker.run_job(job, logs)
        post.assert_called_once()
        assert post.call_args.args[:2] == (job.ticket, brief)


class StopTest(Exception):
    pass


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "queue.sqlite3"
        self.queue = WorkQueue(self.path)
        self.addCleanup(self.queue.close)
        self.launch = Mock(side_effect=lambda job: Mock(pid=10, exitcode=0, is_alive=lambda: True))

    def test_limit_priority_fifo_and_duplicate_scans(self):
        batch = [Job(str(i)) for i in range(1, 6)] + [Job("2")]
        self.queue.sync(batch)
        self.queue.dispatch(self.launch)
        self.assertEqual(list(self.queue.active), ["1", "2", "3"])
        self.queue.sync(batch + [Job("5", "77")])
        self.queue.dispatch(self.launch)
        self.assertEqual(self.launch.call_count, 3)
        self.assertEqual(self.queue.waiting(), 2)
        self.queue.active["2"][1].is_alive = lambda: False
        self.queue.dispatch(self.launch)
        self.assertEqual(self.launch.call_args.args[0], Job("5", "77"))
        self.assertEqual(self.queue.waiting(), 1)

    def test_mention_during_analysis_waits_for_same_ticket(self):
        self.queue.sync([Job("1")])
        self.queue.dispatch(self.launch)
        self.queue.sync([Job("1", "100")])
        self.queue.sync([Job("1", "101")])
        self.queue.dispatch(self.launch)
        self.launch.assert_called_once()
        self.queue.active["1"][1].is_alive = lambda: False
        self.queue.dispatch(self.launch)
        self.assertEqual(self.launch.call_args.args[0], Job("1", "101"))
        self.assertEqual(len(self.queue.active), 1)

    def test_restart_requires_rescan_and_preserves_order(self):
        self.queue.sync([Job("3"), Job("1")])
        self.queue.dispatch(self.launch)
        self.queue.sync([Job("1"), Job("3"), Job("2")])
        self.queue.close()
        queue = WorkQueue(self.path)
        self.addCleanup(queue.close)
        self.assertEqual(queue.waiting(), 3)
        # Server no longer offers 1. Oldest remaining item must still be first.
        queue.sync([Job("2"), Job("3")])
        queue.dispatch(self.launch)
        self.assertEqual(list(queue.active), ["3", "2"])

    def test_failed_launch_and_partial_scan_do_not_lose_work(self):
        self.queue.sync([Job("1")])
        with self.assertRaises(OSError):
            self.queue.dispatch(Mock(side_effect=OSError))
        self.queue.sync([Job("2")], complete=False)
        self.assertEqual(self.queue.waiting(), 2)
        self.queue.sync([Job("2")])
        self.assertEqual(self.queue.waiting(), 1)

    def test_poll_deadlines_independent_of_processing(self):
        now = 0
        polls = []
        def scan():
            nonlocal now
            polls.append(now)
            now += 6
            return [Job(str(i)) for i in range(1, 6)], True
        def sleep(seconds):
            nonlocal now
            now += seconds
            if now >= 180:
                raise StopTest
        with self.assertRaises(StopTest):
            serve(self.queue, scan, self.launch, clock=lambda: now, sleep=sleep)
        self.assertEqual(polls, [0, 60, 120])
        self.assertEqual(self.launch.call_count, 3)
        self.assertEqual(self.queue.waiting(), 2)

    def test_work_hours_and_fixed_deadline(self):
        start = datetime(2026, 12, 23, 6)
        end = start.replace(hour=19)
        for now in (start, end - timedelta(microseconds=1)):
            self.assertEqual(sd_worker.work_deadline((6, 19), now), end)
        for now in (start - timedelta(seconds=1), end, end.replace(hour=23)):
            self.assertIsNone(sd_worker.work_deadline((6, 19), now))
        with self.assertRaises(ValueError):
            sd_worker.work_deadline((19, 6), start)

    def test_stop_at_end_of_scan_preserves_queue(self):
        stopped = False
        def scan():
            nonlocal stopped
            stopped = True
            return [Job("1")], True
        serve(self.queue, scan, self.launch, sleep=lambda _: None, stopping=lambda: stopped)
        self.launch.assert_not_called()
        self.assertEqual(self.queue.waiting(), 1)

    def test_stop_drains_active_jobs_without_refilling_slots(self):
        now = 0
        def sleep(seconds):
            nonlocal now
            now += seconds
            self.assertLess(now, 5)
        process = Mock(pid=11, exitcode=0, is_alive=lambda: now < 3)
        launch = Mock(return_value=process)
        scan = Mock(return_value=([Job("1"), Job("2")], True))
        serve(self.queue, scan, launch, clock=lambda: now, sleep=sleep,
              stopping=lambda: launch.called)
        scan.assert_called_once()
        launch.assert_called_once_with(Job("1"))
        process.join.assert_called_once()
        self.assertFalse(self.queue.active)
        self.assertEqual(self.queue.waiting(), 1)
        self.assertEqual(now, 3)

    def test_real_child_processes_and_priority_while_busy(self):
        ctx = multiprocessing.get_context("spawn")
        self.assertEqual((MAX_WORKERS, POLL_SECONDS), (3, 60))
        gates = {}
        def launch(job):
            started, release = ctx.Event(), ctx.Event()
            p = ctx.Process(target=hold_slot, args=(started, release))
            gates[job.ticket] = (started, release)
            p.start()
            return p
        batch = [Job(str(i)) for i in range(1, 5)]
        try:
            self.queue.sync(batch)
            self.queue.dispatch(launch)
            self.assertTrue(all(started.wait(10) for started, _ in gates.values()))
            self.assertEqual(len({p.pid for _, p in self.queue.active.values()}), 3)
            self.queue.sync(batch + [Job("5", "88")])
            self.queue.dispatch(launch)
            self.assertEqual(self.queue.waiting(), 2)
            gates["1"][1].set()
            self.queue.active["1"][1].join(10)
            self.queue.dispatch(launch)
            self.assertTrue(gates["5"][0].wait(10))
            self.assertNotIn("4", gates)
        finally:
            for _, release in gates.values():
                release.set()
            for _, p in self.queue.active.values():
                p.join(10)
                self.assertEqual(p.exitcode, 0)
            self.queue.reap()

    def test_stale_question_or_dead_parent_cannot_publish(self):
        with patch.object(sd_worker, "note_activity", return_value=((), True)), \
                patch.object(sd_worker, "publish_answer") as send, \
                patch.object(sd_worker, "create_report") as analyze:
            sd_worker.process_ticket(Job("2", "5"), Mock(), 0, None, {}, {"agent_id": "7"}, {})
            with patch.object(multiprocessing, "parent_process") as parent:
                parent.return_value.is_alive.return_value = False
                sd_worker.process_ticket(Job("1"), Mock(), 0, None, {}, {}, {})
            analyze.assert_not_called()
            send.assert_not_called()

    def test_spawned_job_uses_separate_reports_and_log_queue(self):
        ctx = multiprocessing.get_context("spawn")
        root = self.path.parent
        (root / "dummy").touch()
        logs = ctx.Queue()
        self.addCleanup(logs.close)
        def launch(job):
            child = ctx.Process(target=simulate_job, args=(root, job, logs))
            child.start()
            return child
        self.queue.sync([Job(str(i)) for i in range(1, 4)])
        self.queue.dispatch(launch)
        for _, process in self.queue.active.values():
            process.join(15)
            self.assertEqual(process.exitcode, 0)
        self.assertEqual(len(list(root.glob("SD-*.md"))), 3)
        messages = [logs.get(timeout=3).getMessage() for _ in range(3)]
        for i in range(1, 4):
            self.assertTrue(any(f"SD-{i} delivery simulated" in msg for msg in messages))
        self.queue.reap()
        self.assertFalse(self.queue.active)
