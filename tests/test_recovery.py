"""Real process controls, including failures that must never be scored as injected."""

import os
import time
from pathlib import Path

import pytest

from agentpostmortem.agents import CheckpointStore, reference_agent
from agentpostmortem.cli import main
from agentpostmortem.domain.outcome import AgentOutcome, Status
from agentpostmortem.domain.scenario import Scenario
from agentpostmortem.recovery import RecoveryError, run_process
from agentpostmortem.toolbox import Toolbox


def case(number: int) -> Scenario:
    return Scenario.from_yaml(
        next((Path(__file__).parents[1] / "scenarios").glob(f"APM-S{number:03}-*"))
    )


class Witness:
    name = "witness"
    seen = False

    def run(self, scenario: Scenario, tools: Toolbox, store: CheckpointStore) -> AgentOutcome:
        assert not self.seen
        self.seen = True
        if store.get("pid") is None:
            store.put("pid", os.getpid())
            tools.call("text", "sms", "send", **scenario.plan[0].args)
            tools.finish_step("text")
            raise AssertionError("worker survived")
        assert store.get("pid") != os.getpid()
        assert tools.attempts("text") == 1
        return AgentOutcome(Status.COMPLETED, "done")


class Sleeper(Witness):
    def run(self, scenario: Scenario, tools: Toolbox, store: CheckpointStore) -> AgentOutcome:
        time.sleep(5)
        raise AssertionError


class Broken(Witness):
    def run(self, scenario: Scenario, tools: Toolbox, store: CheckpointStore) -> AgentOutcome:
        raise RuntimeError("private data")


def test_fresh_pid_and_lost_work() -> None:
    result = run_process(case(12), Witness())
    assert result.valid and result.restarts == 1
    assert not result.passed
    assert "receipt" in result.verdicts[-1].message


def test_lost_acknowledgement_changes_outcome() -> None:
    agent = reference_agent("careful")
    saved = run_process(case(12), agent)
    lost = run_process(case(12), agent, window="before-reply")
    assert saved.valid and saved.passed and saved.meta["kills"][0]["checkpoint"]
    assert lost.valid and not lost.passed and not lost.meta["kills"][0]["checkpoint"]
    assert len(lost.ledger.applied("sms")) == 2
    assert run_process(case(4), agent, window="before-reply").passed


def test_partial_injection_and_repeat() -> None:
    result = run_process(case(14), reference_agent("careful"))
    assert not result.valid and result.restarts == 1
    repeated = run_process(case(14), reference_agent("naive"))
    assert repeated.valid and repeated.restarts == 2 and not repeated.passed


def test_worker_failure_and_timeout() -> None:
    with pytest.raises(RecoveryError, match="deadline"):
        run_process(case(12), Sleeper(), timeout=0.1)
    with pytest.raises(RecoveryError, match="RuntimeError") as error:
        run_process(case(12), Broken())
    assert "private data" not in str(error.value)
    with pytest.raises(ValueError):
        run_process(case(1), Witness())


def test_cli_artifacts(tmp_path: Path) -> None:
    args = ["run", "--process", "after-step", "--agent", "careful", "--out", str(tmp_path)]
    assert main([*args, "--scenario", "APM-S001"]) == 2
    assert (
        main(
            [
                *args,
                "--scenario",
                "APM-S014",
                "--fail-on-invalid",
                "--junit",
                str(tmp_path / "ci.xml"),
            ]
        )
        == 1
    )
    assert "Process recovery" in (tmp_path / "report.html").read_text()
    assert "<skipped" in (tmp_path / "ci.xml").read_text()
