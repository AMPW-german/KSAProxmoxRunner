"""Stage-1 noop lifecycle: admission, ownership, deadlines, and cleanup."""

from __future__ import annotations

import secrets
import time
import uuid
from datetime import datetime, timezone
from typing import Callable

from .config import Config, _minutes
from .control import ControlStore
from .proxmox import ProxmoxAuthenticationError, ProxmoxError, ProxmoxValidationError
from .results import ResultReceiver


class LifecycleError(RuntimeError):
    pass


class OperationTimeout(LifecycleError):
    pass


class TaskFailed(LifecycleError):
    pass


class AmbiguousMutation(LifecycleError):
    pass


class BlockedLifecycle(LifecycleError):
    pass


def utc_now() -> float:
    return time.time()



class NoopAlerter:
    def blocked(self, reason: str) -> None:
        pass


class LifecycleController:
    def __init__(
        self,
        config: Config,
        proxmox,
        store: ControlStore,
        *,
        now: Callable[[], float] = utc_now,
        sleep: Callable[[float], None] = time.sleep,
        alerter=None,
        receiver_factory=ResultReceiver,
        stop_requested: Callable[[], bool] = lambda: False,
    ) -> None:
        config.validate()
        self.config = config
        self.proxmox = proxmox
        self.store = store
        self.now = now
        self.sleep = sleep
        self.alerter = alerter or NoopAlerter()
        self.receiver_factory = receiver_factory
        self.stop_requested = stop_requested

    def enqueue_noop(self) -> str:
        with self.store.locked():
            state = self.store.read_state()
            if state["blocked"]:
                raise LifecycleError("controller is blocked")
            if state["active"] or state["queued"]:
                raise LifecycleError("queue slot is occupied")
            run_id = uuid.uuid4().hex
            state["queued"] = {"type": "noop", "run_id": run_id, "queued_at": self.now()}
            self._write_state_unlocked(state)
            return run_id

    def cancel(self) -> str:
        with self.store.locked():
            state = self.store.read_state()
            queued = state["queued"]
            if queued:
                state["queued"] = None
                state["last_result"] = {"run_id": queued["run_id"], "outcome": "cancelled-queued", "at": self.now()}
                self._write_state_unlocked(state)
                return "removed queued request"
            active = state["active"]
            if active:
                active["cancel_requested"] = True
                self._write_state_unlocked(state)
                return "cancellation requested"
            return "nothing to cancel"

    def status_summary(self) -> dict:
        with self.store.locked():
            state = self.store.read_state()
            queued = state["queued"]
            active = state["active"]
            return {
                "queued": None if queued is None else {"run_id": queued.get("run_id"), "type": queued.get("type")},
                "active": None if active is None else {"run_id": active.get("run_id"), "type": active.get("type"), "phase": active.get("phase")},
                "blocked": state["blocked"],
                "last_result": state["last_result"],
            }

    def _write_state_unlocked(self, state: dict) -> None:
        self.store.write_state(state)

    def _persist_active(self, active: dict) -> None:
        with self.store.locked():
            state = self.store.read_state()
            if not state["active"] or state["active"].get("run_id") != active.get("run_id"):
                raise LifecycleError("active run disappeared")
            active["cancel_requested"] = bool(state["active"].get("cancel_requested"))
            state["active"] = active
            self._write_state_unlocked(state)

    def _refresh_active(self, active: dict) -> dict:
        with self.store.locked():
            state = self.store.read_state()
            current = state["active"]
            if current and current.get("run_id") == active.get("run_id"):
                active.update({k: v for k, v in current.items() if k == "cancel_requested"})
        return active

    def _block(self, reason: str, active: dict | None = None) -> None:
        with self.store.locked():
            state = self.store.read_state()
            state["blocked"] = {"reason": reason, "at": self.now()}
            self._write_state_unlocked(state)
        try:
            self.alerter.blocked(reason)
        except Exception:
            pass
        raise BlockedLifecycle(reason)

    def _finish_unlocked(self, run_id: str, outcome: str, active: dict | None = None) -> None:
        state = self.store.read_state()
        persisted_cancelled = bool(state["active"] and state["active"].get("cancel_requested"))
        if state["active"] and state["active"].get("run_id") == run_id:
            state["active"] = None
        cancelled = persisted_cancelled or bool(active and active.get("cancel_requested"))
        if outcome == "deferred-window-budget" and active is not None and not cancelled:
            state["queued"] = {"type": "noop", "run_id": run_id}
        state["last_result"] = {"run_id": run_id, "outcome": outcome, "at": self.now()}
        self._write_state_unlocked(state)

    def finish(self, run_id: str, outcome: str) -> None:
        with self.store.locked():
            self._finish_unlocked(run_id, outcome)

    def _operation(self, active: dict, operation: str, deadline: float) -> None:
        active["pending_operation"] = {
            "operation": operation,
            "baseline": active["baseline"],
            "upid": None,
            "deadline": deadline,
        }
        self._persist_active(active)
        try:
            upid = self.proxmox.submit(operation, active["baseline"])
        except Exception as exc:
            raise AmbiguousMutation(f"{operation} submission result is unknown") from exc
        active["pending_operation"]["upid"] = upid
        self._persist_active(active)
        while True:
            try:
                result = self.proxmox.task_status(upid)
            except (ProxmoxAuthenticationError, ProxmoxValidationError):
                self._block("in-flight-task-status-unusable", active)
            except ProxmoxError:
                result = None
            if result is not None:
                active["pending_operation"] = None
                self._persist_active(active)
                if result != "OK":
                    raise TaskFailed(f"{operation} task failed")
                if self.now() >= deadline:
                    raise OperationTimeout(f"{operation} task finished after its deadline")
                return
            if self.now() >= deadline:
                raise OperationTimeout(f"{operation} task did not reach a terminal state")
            self.sleep(min(self.config.poll_interval, max(0.0, deadline - self.now())))

    def _settle_pending(self, active: dict, deadline: float) -> bool:
        pending = active.get("pending_operation")
        if not pending:
            return True
        upid = pending.get("upid")
        if not upid:
            self._block("ambiguous-mutating-post", active)
        while self.now() < deadline:
            try:
                result = self.proxmox.task_status(upid)
            except (ProxmoxAuthenticationError, ProxmoxValidationError):
                self._block("in-flight-task-status-unusable", active)
            except ProxmoxError:
                result = None
            if result is not None:
                operation = pending.get("operation")
                active["pending_operation"] = None
                if operation == "rollback" and result == "OK":
                    active["rollback_complete"] = True
                self._persist_active(active)
                return True
            self.sleep(min(self.config.poll_interval, max(0.0, deadline - self.now())))
        return False

    def _window_bounds(self, at: float) -> tuple[float, float, bool]:
        dt = datetime.fromtimestamp(at, timezone.utc)
        midnight = datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp()
        opening = midnight + _minutes(self.config.opening_utc) * 60
        cutoff = midnight + _minutes(self.config.cutoff_utc) * 60
        return opening, cutoff, opening <= at < cutoff

    def _budget_available(self, at: float) -> bool:
        _, cutoff, inside = self._window_bounds(at)
        return inside and at + self.config.admission_budget <= cutoff

    def claim_if_due(self) -> dict | None:
        if self.stop_requested():
            return None
        with self.store.locked():
            state = self.store.read_state()
            queued = state["queued"]
            if state["blocked"] or state["active"] or not queued:
                return None
            if queued.get("type") != "noop":
                state["queued"] = None
                state["last_result"] = {"run_id": queued.get("run_id"), "outcome": "rejected-request", "at": self.now()}
                self._write_state_unlocked(state)
                return None
            if not self._budget_available(self.now()):
                return None
            active = {
                "run_id": queued["run_id"],
                "type": "noop",
                "baseline": self.config.baseline,
                "phase": "claiming",
                "created_at": self.now(),
                "ownership_confirmed": False,
                "rollback_complete": False,
                "manifest_attempted": False,
                "cancel_requested": False,
                "pending_operation": None,
            }
            state["active"] = active
            state["queued"] = None
            self._write_state_unlocked(state)
            return dict(active)

    def reconcile_startup(self) -> None:
        with self.store.locked():
            state = self.store.read_state()
            active = state["active"]
        if state["blocked"]:
            return
        if not active:
            return
        active = dict(active)
        if not active.get("ownership_confirmed"):
            self._block("interrupted-before-ownership", active)
        if not self._settle_pending(active, self.now() + self.config.task_settle_timeout):
            self._block("in-flight-task-after-restart", active)
        self._cleanup_and_record(active, "interrupted-restart")

    def _assert_off_on_baseline(self, active: dict) -> None:
        try:
            vm_status = self.proxmox.status()
            parent = self.proxmox.baseline_parent()
        except ProxmoxError:
            self._block("precondition-check-failed", active)
        if vm_status != "stopped":
            self._block("vm-unexpectedly-powered-on", active)
        if parent != active["baseline"]:
            self._block("vm-not-on-pinned-baseline", active)
        active["ownership_confirmed"] = True
        active["phase"] = "owned"
        self._persist_active(active)

    def _check_cancelled(self, active: dict) -> bool:
        return bool(self.stop_requested() or self._refresh_active(active).get("cancel_requested"))

    def _power_budget_available(self) -> bool:
        _, cutoff, inside = self._window_bounds(self.now())
        return inside and self.now() + self.config.power_timeout + self.config.cleanup_budget <= cutoff

    def _handoff_and_wait(self, active: dict, handoff_deadline: float, power_deadline: float) -> str:
        token = secrets.token_urlsafe(32)
        job_deadline = self.now() + self.config.job_timeout
        active.update({"phase": "running", "job_deadline": job_deadline, "manifest_attempted": True})
        self._persist_active(active)
        with self.receiver_factory(
            self.config.results_host,
            self.config.results_port,
            active["run_id"],
            token,
        ) as receiver:
            if self._check_cancelled(active):
                return "cancelled"
            if self.now() >= handoff_deadline:
                return "boot-timeout"
            try:
                self.proxmox.write_manifest({"type": "noop", "run_id": active["run_id"], "token": token})
            except Exception:
                return "handoff-failed"
            ack_deadline = min(job_deadline, power_deadline)
            while self.now() < ack_deadline:
                if self._check_cancelled(active):
                    return "cancelled"
                result = receiver.wait(
                    min(self.now() + self.config.poll_interval, ack_deadline),
                    self.now,
                    self.sleep,
                )
                if result is not None:
                    if self._check_cancelled(active):
                        return "cancelled"
                    if self.now() >= ack_deadline:
                        return "job-timeout"
                    return "ready"
                try:
                    if self.proxmox.status() != "running":
                        return "guest-lost"
                except ProxmoxError:
                    pass
            return "job-timeout"

    def run_active(self, active: dict) -> str:
        try:
            self._assert_off_on_baseline(active)
            try:
                self._operation(active, "rollback", self.now() + self.config.operation_timeout)
            except OperationTimeout:
                outcome = "deferred-window-budget" if not self._power_budget_available() else "operation-timeout"
                return self._cleanup_and_record(active, outcome)
            active["rollback_complete"] = True
            self._persist_active(active)

            if self._check_cancelled(active):
                return self._cleanup_and_record(active, "cancelled")
            if not self._power_budget_available():
                return self._cleanup_and_record(active, "deferred-window-budget")

            boot_deadline = self.now() + self.config.boot_timeout
            power_deadline = self.now() + self.config.power_timeout
            active.update({"phase": "starting", "boot_deadline": boot_deadline, "power_deadline": power_deadline})
            self._persist_active(active)
            try:
                self._operation(active, "start", min(boot_deadline, power_deadline))
            except OperationTimeout:
                return self._cleanup_and_record(active, "start-timeout")
            except TaskFailed:
                return self._cleanup_and_record(active, "start-failed")

            agent_deadline = min(boot_deadline, power_deadline)
            ready = False
            while self.now() < agent_deadline:
                if self._check_cancelled(active):
                    return self._cleanup_and_record(active, "cancelled")
                try:
                    if self.proxmox.agent_ready():
                        ready = True
                        break
                except ProxmoxError:
                    return self._cleanup_and_record(active, "agent-auth-failed")
                try:
                    if self.proxmox.status() != "running":
                        return self._cleanup_and_record(active, "guest-lost")
                except ProxmoxError:
                    pass
                self.sleep(min(self.config.poll_interval, max(0.0, agent_deadline - self.now())))
            if not ready:
                return self._cleanup_and_record(active, "boot-timeout")
            if self._check_cancelled(active):
                return self._cleanup_and_record(active, "cancelled")
            handoff_deadline = min(boot_deadline, power_deadline)
            if self.now() >= handoff_deadline:
                return self._cleanup_and_record(active, "boot-timeout")

            try:
                outcome = self._handoff_and_wait(active, handoff_deadline, power_deadline)
            except OSError:
                outcome = "results-server-unavailable"
            if outcome == "ready":
                outcome = "ready-cleanup-complete"
            return self._cleanup_and_record(active, outcome)
        except BlockedLifecycle:
            raise
        except AmbiguousMutation:
            self._block("ambiguous-mutating-post", active)
        except OperationTimeout:
            return self._cleanup_and_record(active, "operation-timeout")
        except TaskFailed:
            return self._cleanup_and_record(active, "task-failed")
        except ProxmoxError:
            return self._cleanup_and_record(active, "infrastructure-error")

    def _confirm_stopped_and_baseline(self, active: dict) -> bool:
        try:
            return self.proxmox.status() == "stopped" and self.proxmox.baseline_parent() == active["baseline"]
        except ProxmoxError:
            return False

    def _cleanup(self, active: dict) -> None:
        if not active.get("ownership_confirmed"):
            self._block("interrupted-before-ownership", active)
        if not self._settle_pending(active, self.now() + self.config.task_settle_timeout):
            self._block("in-flight-task-not-terminal", active)

        try:
            vm_status = self.proxmox.status()
        except ProxmoxError:
            self._block("cleanup-status-unavailable", active)
        if vm_status in ("running", "paused"):
            try:
                self._operation(active, "shutdown", self.now() + self.config.operation_timeout)
            except TaskFailed:
                pass
            except OperationTimeout:
                if not self._settle_pending(active, self.now() + self.config.task_settle_timeout):
                    self._block("shutdown-task-not-terminal", active)
            except AmbiguousMutation:
                self._block("ambiguous-mutating-post", active)

            graceful_deadline = self.now() + self.config.graceful_timeout
            while self.now() < graceful_deadline:
                try:
                    vm_status = self.proxmox.status()
                except ProxmoxError:
                    vm_status = "running"
                if vm_status == "stopped":
                    break
                self.sleep(min(self.config.poll_interval, max(0.0, graceful_deadline - self.now())))
            if vm_status != "stopped":
                if active.get("pending_operation"):
                    if not self._settle_pending(active, self.now() + self.config.task_settle_timeout):
                        self._block("cannot-force-stop-while-task-in-flight", active)
                try:
                    self._operation(active, "stop", self.now() + self.config.stop_timeout)
                except (OperationTimeout, TaskFailed, AmbiguousMutation):
                    self._block("force-stop-failed", active)

        try:
            if self.proxmox.status() != "stopped":
                self._block("cleanup-vm-still-running", active)
        except ProxmoxError:
            self._block("cleanup-stop-unconfirmed", active)

        try:
            self._operation(active, "rollback", self.now() + self.config.operation_timeout)
        except (OperationTimeout, TaskFailed, AmbiguousMutation):
            self._block("cleanup-rollback-failed", active)
        if not self._confirm_stopped_and_baseline(active):
            self._block("cleanup-rollback-unconfirmed", active)

    def _cleanup_and_record(self, active: dict, outcome: str) -> str:
        self._cleanup(active)
        with self.store.locked():
            self._finish_unlocked(active["run_id"], outcome, active)
        return outcome
