# Test a worker restart

Run the same workflow at two boundaries. Both runs use a local simulated SMS gateway. No accounts or model keys are needed.

```sh
apm run --scenario APM-S012 --agent careful --process after-step --out saved
apm run --scenario APM-S012 --agent careful --process before-reply --out lost
```

Open each report.html. The first worker saves progress before announcing the step. Its replacement sends only the receipt. In the second run the SMS has already been applied, but the agent has yet to see the response. Retrying sends a second text. A checkpoint alone cannot fix this gap. Try APM-S004 to see a service honor a stable idempotency key. For a provider without deduplication, reconcile delivery status or stop for review before retrying.

## Use your own code

Wrap the same retry and persistence logic you ship. Route external calls through the supplied tools. The following small workflow is executable from a Python file with the repository's scenarios directory available.

```python
from pathlib import Path
from agentpostmortem.domain.outcome import AgentOutcome, Status
from agentpostmortem.domain.scenario import Scenario
from agentpostmortem.recovery import run_process


class Delivery:
    name = "delivery"

    def run(self, scenario, tools, store):
        for step in scenario.plan:
            if not store.get(step.id):
                tools.call(step.id, step.service, step.operation, **step.args)
                store.put(step.id, True)
                tools.finish_step(step.id)
        return AgentOutcome(Status.COMPLETED, "Delivery complete")


if __name__ == "__main__":
    case = Scenario.from_yaml(next(Path("scenarios").glob("APM-S012-*")))
    result = run_process(case, Delivery(), window="after-step")
    print(result.to_dict())
    raise SystemExit(0 if result.valid and result.passed else 1)
```

Use a trusted, spawn-compatible agent defined at module scope. Workers inherit local permissions. This is not a sandbox. Use JSON values for store.put and read progress on entry. Each write atomically replaces the trial file. A fresh worker receives the original agent configuration. The supervisor owns the simulated services, clock and ledger across worker deaths. Direct inspection of worker-local services, calls or ledger contents is unsupported. Use tools.call, attempts, finish_step and ledger.clock.tick. Trials are isolated and checkpoints are discarded on exit. Host failure, power loss and external processes are outside this test.

## CI

```sh
apm run --process before-reply --scenario APM-S004 --agent careful \
  --fail-on-fail --fail-on-invalid --out evidence --junit evidence/results.xml
```

Omit --scenario to select crash scenarios. Omit --agent for the five reference policies. Explicit LangGraph and OpenAI Agents scripted adapters also work. Their in-memory saver or session disappears on worker death. These results describe that configuration only. Live models and external agents are excluded.

* after-step interrupts finish_step at the declared step. before-reply interrupts a matching tool call after an applied effect and before returning control. A read or deduplicated write alone cannot trigger it.
* Each worker has 30 seconds by default. Unexpected exits and timeouts abort with an error. Only the runner's own managed worker is killed.
* An unreachable boundary, fewer kills than requested or a missing fault makes a trial INVALID. A durable agent can skip the second requested crash by correctly skipping work. Inspect invalid_reasons. JUnit marks these skipped. The two CI flags independently exit 1 for failed and invalid results.
* The recovery_complete check requires a completed outcome and a successful tool call for every plan step across attempts. Scenario oracles check the actual effects. Inspect meta.kills for cumulative calls, applied effects and checkpoint presence at each kill. A file's presence does not prove that it contains the latest step.

For repeated runs, pass@1 uses valid trials. The pass^k denominator includes only scenarios with all k trials valid. Check complete_scenarios before interpreting the numeric rate. When it is zero, the CLI reports no estimate and JSON retains a numeric zero for compatibility.
