"""A local, model-free handoff, including one real verification action.

Run 'python -m examples.continuation' from a checkout, or use the interpreter
from an environment with Xuanzhi >= 0.7 installed: python -I examples/continuation.py
Only the provider signal is simulated. No credentials, loops or network.
"""
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import time

from xuanzhi.kernel import Store


def receive(root, event):
    """This example has one trusted operation. Never dispatch arbitrary text."""
    with Store(root / "work.sqlite") as db:
        outcome = db.resume("check", "verifier", ttl=120, key="notify-1", signal=event)
        if outcome["action"] != "resumed":
            return outcome["action"]
        lease = outcome["lease"]
        if (outcome["checkpoint_ref"] != "artifact:v1" or outcome["scope"] != "demo"
                or db.lease("check") != lease or db.get("check")["revision"] != outcome["revision"]):
            raise RuntimeError("handoff changed or unrecognized; reconcile before retrying")
        digest = sha256((root / "artifact").read_bytes()).hexdigest()
        if digest != (root / "expected").read_text(encoding="ascii"):
            result = "failed"
        else:
            result = "completed"
        # Never overwrite an existing result. A crash between this file and
        # the transition requires checking the file, not repeating the work.
        with (root / "receipt").open("x", encoding="ascii") as receipt:
            receipt.write(digest)
        db.transition("check", result, expected=outcome["revision"], actor=lease["owner"],
                      fence=lease["fence"], key="finish-check", evidence={"evidence_ref": "receipt"})
        return result


def trial(root):
    sample = b"release artifact\n"
    (root / "artifact").write_bytes(sample)
    (root / "expected").write_text(sha256(sample).hexdigest(), encoding="ascii")
    reset = int(time.time())
    with Store(root / "work.sqlite", clock=lambda: reset - 1) as db:
        db.create("check", "核对安装包摘要", key="create")
        for rev, state in enumerate(("intake", "planning", "planned"), 1):
            db.transition("check", state, expected=rev, key=state)
        db.transition("check", "waiting_resource", expected=4, key="park", evidence=dict(
            reason="quota_window", scope="demo", checkpoint_ref="artifact:v1",
            opt_in=True, effect="not_started", reset_at_s=reset))
        pending = db.resume_status("check")
    # A new connection can reconstruct the wait. A production workflow uses
    # a durable timer and a trusted provider observation, not the fixture below.
    with Store(root / "work.sqlite", readonly=True) as reader:
        status = reader.resume_status("check")
    if pending["action"] != "wait" or status["action"] != "check_quota":
        raise RuntimeError("unexpected wake-up route")
    signal = dict(scope="demo", wait_hash=status["wait_hash"], available=True,
                  observed_at_s=int(time.time()))
    first = receive(root, signal)
    duplicate = receive(root, signal)
    with Store(root / "work.sqlite", readonly=True) as reader:
        verified = reader.verify("check")
    return dict(before_reset=pending["action"], after_reset=status["action"],
                verification=first, duplicate_event=duplicate, ledger_verified=verified["ok"])


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        print(json.dumps(trial(Path(tmp)), indent=2))
