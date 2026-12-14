from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone

from linux.runner.config import Config
from linux.runner.control import ControlStore, FileLock, LockBusy
from linux.runner.lifecycle import BlockedLifecycle, LifecycleController


class FakeClock:
    def __init__(self, value):
        self.value = value
    def now(self):
        return self.value
    def sleep(self, seconds):
        self.value += max(0.0, seconds)


class FakeProxmox:
    def __init__(self, baseline="baseline"):
        self.baseline = baseline
        self.parent = baseline
        self.vm_status = "stopped"
        self.submits = []
        self.manifests = []
        self.tasks = {}
        self.task_counter = 0
        self.agent_ready_result = True
        self.shutdown_stops = True
        self.stop_stops = True
        self.final_parent = baseline
        self.ping_count = 0
    def status(self):
        return self.vm_status
    def baseline_parent(self):
        if self.vm_status == "stopped" and any(op == "rollback" for op, _ in self.submits):
            return self.final_parent
        return self.parent
    def submit(self, operation, baseline):
        assert baseline == self.baseline
        self.submits.append((operation, baseline))
        self.task_counter += 1
        upid = f"UPID:node:{self.task_counter:08x}"
        self.tasks[upid] = "OK"
        if operation == "start":
            self.vm_status = "running"
        elif operation == "shutdown" and self.shutdown_stops:
            self.vm_status = "stopped"
        elif operation == "stop" and self.stop_stops:
            self.vm_status = "stopped"
        return upid
    def task_status(self, upid):
        value = self.tasks.get(upid, "OK")
        if isinstance(value, list):
            if len(value) > 1:
                return value.pop(0)
            return value[0]
        return value
    def agent_ready(self):
        self.ping_count += 1
        return self.agent_ready_result
    def write_manifest(self, manifest):
        self.manifests.append(manifest)


class FakeReceiver:
    next_result = {"run_id": "unused", "type": "noop", "result": "ready"}
    on_wait = None
    def __init__(self, host, port, run_id, token):
        self.run_id = run_id
        self.token = token
    def __enter__(self):
        return self
    def __exit__(self, exc_type, exc, tb):
        return None
    def wait(self, deadline, now, sleep):
        if FakeReceiver.on_wait:
            FakeReceiver.on_wait()
        if FakeReceiver.next_result is not None:
            return dict(FakeReceiver.next_result)
        sleep(max(0.0, deadline - now()))
        return None


def test_config(**overrides):
    values = dict(
        proxmox_url="https://proxmox.invalid",
        proxmox_node="node",
        proxmox_token_file="unused",
        proxmox_ca_file=None,
        baseline="baseline",
        control_dir="unused",
        results_host="127.0.0.1",
        results_port=1,
        opening_utc="00:00",
        cutoff_utc="23:59",
        admission_budget=900,
        boot_timeout=20,
        power_timeout=100,
        job_timeout=20,
        operation_timeout=5,
        graceful_timeout=3,
        stop_timeout=5,
        task_settle_timeout=5,
        cleanup_budget=100,
        poll_interval=1,
    )
    values.update(overrides)
    return Config(**values)


def noon():
    return datetime(2025, 1, 1, 12, tzinfo=timezone.utc).timestamp()


class LifecycleCase(unittest.TestCase):
    def make_controller(self, fake=None, clock=None, stop_requested=None, **config_overrides):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        fake = fake or FakeProxmox()
        clock = clock or FakeClock(noon())
        cfg = test_config(control_dir=self.tmp.name, **config_overrides)
        controller = LifecycleController(
            cfg,
            fake,
            ControlStore(self.tmp.name),
            now=clock.now,
            sleep=clock.sleep,
            receiver_factory=FakeReceiver,
            stop_requested=stop_requested or (lambda: False),
        )
        FakeReceiver.next_result = {"run_id": "unused", "type": "noop", "result": "ready"}
        FakeReceiver.on_wait = None
        return controller, fake, clock

    def claim(self, controller):
        run_id = controller.enqueue_noop()
        active = controller.claim_if_due()
        self.assertIsNotNone(active)
        self.assertEqual(run_id, active["run_id"])
        return active

    def test_success_exact_order_and_one_manifest(self):
        controller, fake, _ = self.make_controller()
        active = self.claim(controller)
        original_submit = fake.submit
        observed = []
        def observing_submit(operation, baseline):
            pending = controller.store.read_state()["active"].get("pending_operation")
            observed.append((operation, pending is not None and pending["upid"] is None))
            return original_submit(operation, baseline)
        fake.submit = observing_submit
        original_write = fake.write_manifest
        def checking_write(manifest):
            state_text = (controller.store.state_path).read_text(encoding="utf-8")
            observed.append(("token-not-persisted", manifest["token"] not in state_text))
            return original_write(manifest)
        fake.write_manifest = checking_write
        outcome = controller.run_active(active)
        self.assertIn(("rollback", True), observed)
        self.assertIn(("token-not-persisted", True), observed)
        self.assertEqual(outcome, "ready-cleanup-complete")
        self.assertEqual([op for op, _ in fake.submits], ["rollback", "start", "shutdown", "rollback"])
        self.assertEqual(len(fake.manifests), 1)
        self.assertEqual(set(fake.manifests[0]), {"type", "run_id", "token"})
        self.assertEqual(fake.manifests[0]["run_id"], active["run_id"])
        self.assertNotIn("token", controller.store.read_state().get("active") or {})
        status = controller.status_summary()
        self.assertIsNone(status["active"])
        self.assertEqual(status["last_result"]["outcome"], "ready-cleanup-complete")

    def test_rejects_powered_on_without_mutation(self):
        fake = FakeProxmox()
        fake.vm_status = "running"
        controller, fake, _ = self.make_controller(fake)
        active = self.claim(controller)
        with self.assertRaises(BlockedLifecycle):
            controller.run_active(active)
        self.assertEqual(fake.submits, [])
        self.assertEqual(controller.status_summary()["blocked"]["reason"], "vm-unexpectedly-powered-on")

    def test_rejects_wrong_baseline_without_mutation(self):
        fake = FakeProxmox()
        fake.parent = "other"
        fake.final_parent = "other"
        controller, fake, _ = self.make_controller(fake)
        active = self.claim(controller)
        with self.assertRaises(BlockedLifecycle):
            controller.run_active(active)
        self.assertEqual(fake.submits, [])
        self.assertEqual(controller.status_summary()["blocked"]["reason"], "vm-not-on-pinned-baseline")


    def test_start_confirmed_after_start_deadline_cleans_without_manifest(self):
        fake = FakeProxmox()
        original_submit = fake.submit
        def delayed_submit(operation, baseline):
            upid = original_submit(operation, baseline)
            if operation == "start":
                fake.tasks[upid] = [None, None, None, None, None, "OK"]
            return upid
        fake.submit = delayed_submit
        controller, fake, _ = self.make_controller(fake, operation_timeout=2, boot_timeout=4)
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "start-timeout")
        self.assertEqual(fake.manifests, [])
        self.assertEqual([op for op, _ in fake.submits], ["rollback", "start", "shutdown", "rollback"])


    def test_terminal_success_exactly_at_operation_deadline_is_timeout_but_cleared(self):
        fake = FakeProxmox()
        original_submit = fake.submit
        first_rollback = {"value": True}
        def deadline_task(operation, baseline):
            upid = original_submit(operation, baseline)
            if operation == "rollback" and first_rollback["value"]:
                first_rollback["value"] = False
                fake.tasks[upid] = [None, None, None, None, None, "OK"]
            return upid
        fake.submit = deadline_task
        controller, fake, _ = self.make_controller(fake=fake, operation_timeout=5)
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "operation-timeout")
        self.assertNotIn(("start", "baseline"), fake.submits)
        self.assertIsNone(controller.store.read_state()["active"])

    def test_boot_timeout_cleans_up(self):
        fake = FakeProxmox()
        fake.agent_ready_result = False
        controller, fake, _ = self.make_controller(fake)
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "boot-timeout")
        self.assertEqual([op for op, _ in fake.submits], ["rollback", "start", "shutdown", "rollback"])
        self.assertEqual(fake.manifests, [])

    def test_job_timeout_cleans_up(self):
        controller, fake, _ = self.make_controller()
        FakeReceiver.next_result = None
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "job-timeout")
        self.assertEqual(len(fake.manifests), 1)
        self.assertEqual(controller.status_summary()["last_result"]["outcome"], "job-timeout")

    def test_guest_stop_is_guest_lost_and_rolls_back(self):
        controller, fake, _ = self.make_controller()
        FakeReceiver.next_result = None
        def stop_guest():
            fake.vm_status = "stopped"
        FakeReceiver.on_wait = stop_guest
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "guest-lost")
        self.assertEqual([op for op, _ in fake.submits], ["rollback", "start", "rollback"])

    def test_cancel_before_start_skips_start(self):
        controller, fake, _ = self.make_controller()
        active = self.claim(controller)
        controller.cancel()
        outcome = controller.run_active(active)
        self.assertEqual(outcome, "cancelled")
        self.assertEqual([op for op, _ in fake.submits], ["rollback", "rollback"])

    def test_cancel_during_job(self):
        controller, fake, _ = self.make_controller()
        FakeReceiver.next_result = None
        FakeReceiver.next_result = None
        def cancel():
            controller.cancel()
            FakeReceiver.on_wait = None
        FakeReceiver.on_wait = cancel
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "cancelled")
        self.assertEqual([op for op, _ in fake.submits], ["rollback", "start", "shutdown", "rollback"])

    def test_force_stop_after_graceful_timeout_with_terminal_tasks(self):
        fake = FakeProxmox()
        fake.shutdown_stops = False
        controller, fake, _ = self.make_controller(fake, graceful_timeout=2)
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "ready-cleanup-complete")
        self.assertEqual([op for op, _ in fake.submits], ["rollback", "start", "shutdown", "stop", "rollback"])

    def test_cleanup_failure_blocks(self):
        fake = FakeProxmox()
        fake.final_parent = "wrong"
        controller, fake, _ = self.make_controller(fake)
        with self.assertRaises(BlockedLifecycle):
            controller.run_active(self.claim(controller))
        state = controller.store.read_state()
        self.assertEqual(state["blocked"]["reason"], "cleanup-rollback-unconfirmed")
        self.assertIsNotNone(state["active"])
        with self.assertRaises(Exception):
            controller.enqueue_noop()

    def test_restart_known_upid_reconciles_without_redelivery(self):
        controller, fake, _ = self.make_controller()
        active = self.claim(controller)
        fake.submit("start", "baseline")
        upid = f"UPID:node:{fake.task_counter:08x}"
        active.update({"ownership_confirmed": True, "phase": "starting", "pending_operation": {"operation": "start", "baseline": "baseline", "upid": upid, "deadline": 1}})
        with controller.store.locked():
            state = controller.store.read_state()
            state["active"] = active
            controller.store.write_state(state)
        controller.reconcile_startup()
        self.assertEqual(fake.manifests, [])
        self.assertEqual(controller.status_summary()["last_result"]["outcome"], "interrupted-restart")
        self.assertIn(("shutdown", "baseline"), fake.submits)

    def test_ambiguous_pending_post_blocks_without_guessing(self):
        controller, fake, _ = self.make_controller()
        active = self.claim(controller)
        active.update({"ownership_confirmed": True, "pending_operation": {"operation": "start", "baseline": "baseline", "upid": None, "deadline": 1}})
        with controller.store.locked():
            state = controller.store.read_state()
            state["active"] = active
            controller.store.write_state(state)
        submits_before = list(fake.submits)
        with self.assertRaises(BlockedLifecycle):
            controller.reconcile_startup()
        self.assertEqual(fake.submits, submits_before)
        self.assertEqual(controller.status_summary()["blocked"]["reason"], "ambiguous-mutating-post")

    def test_queued_work_carries_across_nightly_cutoff(self):
        late = datetime(2025, 1, 1, 23, 50, tzinfo=timezone.utc).timestamp()
        clock = FakeClock(late)
        controller, fake, _ = self.make_controller(clock=clock)
        run_id = controller.enqueue_noop()
        self.assertIsNone(controller.claim_if_due())
        self.assertEqual(controller.store.read_state()["queued"]["run_id"], run_id)
        clock.value = datetime(2025, 1, 2, 0, 1, tzinfo=timezone.utc).timestamp()
        active = controller.claim_if_due()
        self.assertIsNotNone(active)
        self.assertEqual(active["run_id"], run_id)


    def test_restart_non_owned_claim_does_not_mutate_vm(self):
        controller, fake, _ = self.make_controller()
        active = self.claim(controller)
        self.assertFalse(active["ownership_confirmed"])
        with self.assertRaises(BlockedLifecycle):
            controller.reconcile_startup()
        self.assertEqual(fake.submits, [])
        self.assertEqual(fake.manifests, [])
        self.assertEqual(controller.status_summary()["blocked"]["reason"], "interrupted-before-ownership")

    def test_restart_cleanup_uses_persisted_baseline_not_changed_config(self):
        fake = FakeProxmox(baseline="oldbaseline")
        fake.vm_status = "running"
        controller, fake, _ = self.make_controller(fake, baseline="newbaseline")
        active = {
            "run_id": "restart-run",
            "type": "noop",
            "baseline": "oldbaseline",
            "phase": "running",
            "ownership_confirmed": True,
            "rollback_complete": True,
            "manifest_attempted": True,
            "cancel_requested": False,
            "pending_operation": None,
        }
        with controller.store.locked():
            state = controller.store.read_state()
            state["active"] = active
            controller.store.write_state(state)
        controller.reconcile_startup()
        self.assertTrue(all(baseline == "oldbaseline" for _, baseline in fake.submits))
        self.assertEqual(controller.status_summary()["last_result"]["outcome"], "interrupted-restart")

    def test_shutdown_terminal_failure_falls_back_to_stop(self):
        fake = FakeProxmox()
        original_submit = fake.submit
        def failing_shutdown(operation, baseline):
            upid = original_submit(operation, baseline)
            if operation == "shutdown":
                fake.tasks[upid] = "TASK ERROR"
                fake.vm_status = "running"
            return upid
        fake.submit = failing_shutdown
        controller, fake, _ = self.make_controller(fake, graceful_timeout=1)
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "ready-cleanup-complete")
        self.assertEqual([op for op, _ in fake.submits], ["rollback", "start", "shutdown", "stop", "rollback"])


    def test_late_initial_rollback_requeues_original_id_for_next_window(self):
        clock = FakeClock(noon())
        fake = FakeProxmox()
        controller, fake, clock = self.make_controller(fake=fake, clock=clock)
        active = self.claim(controller)
        original_task_status = fake.task_status
        first = True
        def late_task_status(upid):
            nonlocal first
            if first:
                first = False
                clock.value = datetime(2025, 1, 2, 23, 58, tzinfo=timezone.utc).timestamp()
                return "OK"
            return original_task_status(upid)
        fake.task_status = late_task_status
        outcome = controller.run_active(active)
        self.assertEqual(outcome, "deferred-window-budget")
        state = controller.store.read_state()
        self.assertIsNone(state["active"])
        self.assertEqual(state["queued"], {"type": "noop", "run_id": active["run_id"]})
        self.assertNotIn(("start", "baseline"), fake.submits)
        clock.value = datetime(2025, 1, 3, 0, 1, tzinfo=timezone.utc).timestamp()
        reclaimed = controller.claim_if_due()
        self.assertIsNotNone(reclaimed)
        self.assertEqual(reclaimed["run_id"], active["run_id"])

    def test_stop_predicate_during_boot_cancels_and_cleans_up(self):
        stopping = {"value": False}
        fake = FakeProxmox()
        controller, fake, _ = self.make_controller(fake=fake, stop_requested=lambda: stopping["value"])
        def stop_during_ping():
            stopping["value"] = True
            return False
        fake.agent_ready_result = False
        original_ping = fake.agent_ready
        def ping():
            stop_during_ping()
            return original_ping()
        fake.agent_ready = ping
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "cancelled")
        self.assertEqual([op for op, _ in fake.submits], ["rollback", "start", "shutdown", "rollback"])

    def test_stop_predicate_during_job_cancels_and_cleans_up(self):
        stopping = {"value": False}
        controller, fake, _ = self.make_controller(stop_requested=lambda: stopping["value"])
        FakeReceiver.next_result = None
        def stop_now():
            stopping["value"] = True
            FakeReceiver.on_wait = None
        FakeReceiver.on_wait = stop_now
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "cancelled")
        self.assertEqual([op for op, _ in fake.submits], ["rollback", "start", "shutdown", "rollback"])

    def test_queued_only_stop_request_leaves_queue_unchanged(self):
        controller, _, _ = self.make_controller(stop_requested=lambda: True)
        run_id = controller.enqueue_noop()
        self.assertIsNone(controller.claim_if_due())
        state = controller.store.read_state()
        self.assertEqual(state["queued"]["run_id"], run_id)
        self.assertIsNone(state["active"])
        self.assertIsNone(state["last_result"])

    def test_ping_ready_after_deadline_does_not_handoff(self):
        clock = FakeClock(noon())
        fake = FakeProxmox()
        controller, fake, clock = self.make_controller(fake=fake, clock=clock)
        original_ping = fake.agent_ready
        def slow_ping():
            clock.value += 30
            return True
        fake.agent_ready = slow_ping
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "boot-timeout")
        self.assertEqual(fake.manifests, [])


    def test_ack_arriving_exactly_at_deadline_does_not_pass(self):
        clock = FakeClock(noon())
        controller, fake, clock = self.make_controller(clock=clock)
        def arrive_at_deadline():
            state = controller.store.read_state()
            clock.value = state["active"]["job_deadline"]
            FakeReceiver.on_wait = None
        FakeReceiver.on_wait = arrive_at_deadline
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "job-timeout")
        self.assertEqual(controller.status_summary()["last_result"]["outcome"], "job-timeout")

    def test_paused_vm_is_powered_on_for_cleanup(self):
        fake = FakeProxmox()
        original_submit = fake.submit
        def pause_after_start(operation, baseline):
            upid = original_submit(operation, baseline)
            if operation == "start":
                fake.vm_status = "paused"
            return upid
        fake.submit = pause_after_start
        controller, fake, _ = self.make_controller(fake=fake)
        outcome = controller.run_active(self.claim(controller))
        self.assertEqual(outcome, "ready-cleanup-complete")
        self.assertEqual([op for op, _ in fake.submits], ["rollback", "start", "shutdown", "rollback"])

    def test_blocking_control_lock_waits_without_blocking_lifecycle_state(self):
        with tempfile.TemporaryDirectory() as d:
            store = ControlStore(d)
            first = FileLock(store.control_lock_path)
            first.acquire()
            done = []
            def worker():
                with store.locked():
                    done.append(True)
            thread = threading.Thread(target=worker)
            thread.start()
            time.sleep(0.1)
            self.assertEqual(done, [])
            first.release()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(done, [True])
            self.assertIsNone(store.read_state()["blocked"])

    def test_invalid_control_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            store = ControlStore(d)
            for contents in ("[]", "null"):
                store.state_path.write_text(contents, encoding="utf-8")
                with self.assertRaises(ValueError):
                    store.read_state()
                self.assertEqual(store.state_path.read_text(encoding="utf-8"), contents)
            store.state_path.write_text('{"active": []}', encoding="utf-8")
            with self.assertRaises(ValueError):
                store.read_state()
            store.state_path.write_text("not json", encoding="utf-8")
            with self.assertRaises(Exception):
                store.read_state()
            self.assertEqual(store.state_path.read_text(encoding="utf-8"), "not json")

    def test_lock_contention_platform_neutral(self):
        with tempfile.TemporaryDirectory() as d:
            path = ControlStore(d).service_lock_path
            first = FileLock(path)
            first.acquire()
            try:
                with self.assertRaises(LockBusy):
                    FileLock(path).acquire()
            finally:
                first.release()

    @unittest.skipUnless(os.name == "posix", "Linux flock semantics require a POSIX host; WSL is unavailable here")
    def test_linux_flock_contention(self):
        import fcntl
        with tempfile.TemporaryDirectory() as d:
            path = ControlStore(d).service_lock_path
            lock = FileLock(path)
            lock.acquire()
            try:
                probe = open(path, "a+b")
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                probe.close()
            finally:
                lock.release()


if __name__ == "__main__":
    unittest.main()
