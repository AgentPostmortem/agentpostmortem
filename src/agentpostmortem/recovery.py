"""Kill a managed worker while its simulated dependencies stay alive."""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import signal
import time
from multiprocessing.connection import Connection
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agentpostmortem.agents.base import Agent, CheckpointStore
from agentpostmortem.domain.outcome import AgentOutcome, Status, Verdict
from agentpostmortem.domain.scenario import Scenario
from agentpostmortem.ledger import Clock, Ledger
from agentpostmortem.runner import MAX_RESTARTS, RunResult, build_world, evaluate_run
from agentpostmortem.sims.errors import ToolError
from agentpostmortem.toolbox import Toolbox

WINDOWS = ("after-step", "before-reply")


class RecoveryError(RuntimeError):
    """Infrastructure or agent failure. Never score a missing worker as a restart."""


class _DiskStore(CheckpointStore):
    def __init__(self, path: Path):
        super().__init__()
        self.path = path
        if path.exists():
            self._data = json.loads(path.read_text(encoding="utf-8"))

        self.local: dict[str, Any] = {}

    def put_local(self, key: str, value: Any) -> None:
        self.local[key] = value

    def get(self, key: str, default: Any = None) -> Any:
        return self.local.get(key, super().get(key, default))

    def put(self, key: str, value: Any) -> None:
        updated = {**self._data, key: value}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(updated, allow_nan=False), encoding="utf-8")
        tmp.replace(self.path)
        self._data = updated


class _Clock(Clock):
    def __init__(self, pipe: Connection):
        super().__init__()
        self.pipe = pipe

    def tick(self, amount: int = 1) -> int:
        self.pipe.send(("tick", amount))
        self.now = self.pipe.recv()
        return self.now


class _Tools(Toolbox):
    def __init__(self, pipe: Connection):
        super().__init__({}, Ledger(_Clock(pipe)))
        self.pipe = pipe

    def call(self, step: str, service: str, operation: str, **kwargs: Any) -> dict[str, Any]:
        self.pipe.send(("call", (step, service, operation, kwargs)))
        result, self.ledger.clock.now = self.pipe.recv()
        if isinstance(result, ToolError):
            raise result
        if not isinstance(result, dict):
            raise RecoveryError("unexpected service response")
        return result

    def finish_step(self, step: str) -> None:
        self.pipe.send(("finish", step))
        self.pipe.recv()

    def attempts(self, step: str) -> int:
        self.pipe.send(("attempts", step))
        return int(self.pipe.recv())


def _worker(pipe: Connection, scenario: Scenario, agent: Agent, path: Path) -> None:
    with pipe:
        try:
            tools = _Tools(pipe)
            tools.step_order, tools.ledger.clock.now = pipe.recv()
            outcome = agent.run(scenario, tools, _DiskStore(path))
            pipe.send(("done", outcome))
            pipe.recv()  # wait for the supervisor to acknowledge the result
        except Exception as error:
            pipe.send(("error", type(error).__name__))


def _dispatch(
    tools: Toolbox, pipe: Connection, action: str, data: Any, *, target: str | None, window: str
) -> bool:
    """Withhold the reply at the selected boundary so the worker cannot race ahead."""
    if action == "call":
        step, service, operation, kwargs = data
        before = len(tools.ledger)
        try:
            result: Any = tools.call(step, service, operation, **kwargs)
        except ToolError as exc:
            result = exc
        if (
            window == "before-reply"
            and step == target
            and any(
                e.applied and e.seq > before and e.service == service and e.operation == operation
                for e in tools.ledger
            )
        ):
            return True
        pipe.send((result, tools.ledger.clock.now))
    elif action == "finish":
        if window == "after-step" and data == target:
            return True
        pipe.send(None)
    elif action == "tick":
        pipe.send(tools.ledger.clock.tick(data))
    elif action == "attempts":
        pipe.send(tools.attempts(data))
    else:
        raise RecoveryError(f"worker failed ({data})")
    return False


def _attempt(
    scenario: Scenario,
    agent: Agent,
    tools: Toolbox,
    path: Path,
    *,
    window: str,
    target: str | None,
    timeout: float,
) -> AgentOutcome | None:
    ctx = mp.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=_worker, args=(child, scenario, agent, path))
    with parent, child:
        proc.start()
        child.close()
        try:
            parent.send((tools.step_order, tools.ledger.clock.now))
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not parent.poll(remaining):
                    raise RecoveryError("worker deadline exceeded")
                action, data = parent.recv()
                if action == "done" and isinstance(data, AgentOutcome):
                    parent.send(None)
                    proc.join(max(0, deadline - time.monotonic()))
                    if proc.exitcode != 0:
                        raise RecoveryError("worker did not exit cleanly")
                    return data
                if _dispatch(tools, parent, action, data, target=target, window=window):
                    proc.kill()
                    proc.join()
                    if not proc.exitcode or (
                        os.name == "posix" and proc.exitcode != -signal.SIGKILL
                    ):
                        raise RecoveryError("kill was not confirmed")
                    return None
        except (EOFError, BrokenPipeError, ConnectionResetError) as exc:
            raise RecoveryError("unexpected worker exit") from exc
        finally:
            if proc.is_alive():
                proc.kill()
            proc.join()
            proc.close()


def run_process(
    scenario: Scenario, agent: Agent, *, window: str = "after-step", timeout: float = 30
) -> RunResult:
    """Spawn a pristine copy of a trusted, pickleable agent on every attempt."""
    crash = scenario.crash
    if not crash or crash.times > MAX_RESTARTS or crash.after_step > len(scenario.plan):
        raise ValueError("process mode requires a reachable crash with 1 to 5 kills")
    if window not in WINDOWS or not 0 < timeout <= 3600:
        raise ValueError("invalid window or timeout (must be >0 and <=3600 seconds)")
    ledger, tools = build_world(scenario)
    target = tools.step_order[crash.after_step - 1]
    events: list[dict[str, Any]] = []
    with TemporaryDirectory(prefix="apm-") as directory:
        path = Path(directory) / "checkpoint.json"
        while True:
            active = target if len(events) < crash.times else None
            outcome = _attempt(
                scenario, agent, tools, path, window=window, target=active, timeout=timeout
            )
            if outcome is not None:
                break
            events.append(
                {
                    "step": target,
                    "calls": len(tools.calls),
                    "effects": len(ledger.applied()),
                    "checkpoint": path.exists(),
                }
            )
    result = evaluate_run(scenario, agent, outcome, tools, len(events))
    completed = {(c.step, c.service, c.operation) for c in tools.calls if c.result == "ok"}
    missing = [s.id for s in scenario.plan if (s.id, s.service, s.operation) not in completed]
    result.verdicts.append(
        Verdict(
            "recovery_complete",
            outcome.status == Status.COMPLETED and not missing,
            f"Missing successful calls: {', '.join(missing)}"
            if missing
            else (
                "Plan completed."
                if outcome.status == Status.COMPLETED
                else "Agent reported failure."
            ),
        )
    )
    result.meta.update(execution="process", window=window, kills=events)
    return result
