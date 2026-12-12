"""Offline, synthetic product experiment; no timer, model calls or external writes.

Run from the repository root: python -m benchmarks.continuity_trial
Only a temporary ledger is written. These examples are not a resumption policy.
"""
import json
from pathlib import Path
import tempfile

from xuanzhi.kernel import Store


def classify(handoff, *, now, available):
    """Classify a verified snapshot; never authorize or initiate an action."""
    state = handoff["task"]["state"]
    lease = handoff.get("lease", {}).get("state")
    if lease == "active":
        return "other_owner"
    if state == "running" and lease in {"expired", "released"}:
        return "reconcile"
    if state != "waiting_resource":
        return "hold"
    meta = handoff["recent_events"][-1]["evidence"]
    reset = meta.get("reset_at_s")
    checkpoint = meta.get("checkpoint_ref")
    if (meta.get("reason") != "quota_window" or meta.get("opt_in") is not True
            or type(reset) is not int or reset <= 0
            or type(checkpoint) is not str or not checkpoint.strip()):
        return "hold"
    if now < reset:
        return "wait"
    if available is not True:
        return "check_quota"
    if meta.get("effect") != "not_started":
        return "reconcile"
    return "candidate"


def trial():
    # Synthetic clock, not live provider time. Values are Unix seconds.
    due = 2_000_000_000
    reset = dict(reason="quota_window", opt_in=True, reset_at_s=due,
                 checkpoint_ref="run:42", effect="not_started")
    cases = {
        # Last state, event evidence, current provider availability, expected routing.
        "ready": ("waiting_resource", reset, True, "candidate"),
        "still_limited": ("waiting_resource", reset, False, "check_quota"),
        "no_fresh_signal": ("waiting_resource", reset, None, "check_quota"),
        "later": ("waiting_resource", dict(reset, reset_at_s=due + 1), True, "wait"),
        "billing": ("waiting_resource", dict(reset, reason="no_credit"), True, "hold"),
        "ambiguous": ("waiting_resource", dict(reset, reason="rate_limit"), True, "hold"),
        "missing_time": ("waiting_resource", dict(reset, reset_at_s=None), True, "hold"),
        "no_opt_in": ("waiting_resource", dict(reset, opt_in=False), True, "hold"),
        "missing_ref": ("waiting_resource", dict(reset, checkpoint_ref=None), True, "hold"),
        "unknown_effect": ("waiting_resource", dict(reset, effect="unknown"), True, "reconcile"),
        "other_worker": ("waiting_resource", reset, True, "other_owner"),
        "stopped": ("cancelled", reset, True, "hold"),
        "asked": ("waiting_user", reset, True, "hold"),
        "needs_approval": ("waiting_approval", reset, True, "hold"),
        "finished": ("completed", reset, True, "hold"),
        "disconnected": ("running", {}, True, "reconcile"),
    }
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "experiment.sqlite"
        with Store(path, clock=lambda: due - 5) as db:
            for name, (state, evidence, _, _) in cases.items():
                db.create(name, name, key=name + ":create")
                steps = ["intake", "planning", "planned", "running"]
                if name in {"stopped", "finished"}:
                    steps += ["waiting_resource"]
                    if name == "finished":
                        steps.append("running")
                if state != "running":
                    steps.append(state)
                for rev, step in enumerate(steps, 1):
                    db.transition(name, step, expected=rev, key=f"{name}:{rev}",
                                  evidence=evidence if step == "waiting_resource" else {})
            db.claim("other_worker", "active", key="held", ttl=60)
            db.claim("disconnected", "lost", key="expiry", ttl=5)
        # Fresh reader after the writer exits. New connection, no in-memory history.
        with Store(path, readonly=True, clock=lambda: due) as db:
            by_stage = {stage: [i["task"]["task_id"] for i in db.queue(stage)["items"]]
                        for stage in ("intake", "planning", "execution", "review", "reconcile")}
            out = {}
            for name, (_, _, available, expected) in cases.items():
                route = classify(db.handoff(name, limit=1), now=due, available=available)
                if route != expected:
                    raise AssertionError((name, route, expected))
                out[name] = route
            if by_stage != dict(intake=[], planning=[], execution=[], review=[], reconcile=["disconnected"]):
                raise AssertionError("revisit the published v0.6 baseline", by_stage)
            return {"v0_6_queues": by_stage, "experimental_routes": out}


if __name__ == "__main__":
    print(json.dumps(trial(), indent=2))
