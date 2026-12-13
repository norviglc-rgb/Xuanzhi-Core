"""Run a deterministic startup drill with no service, model, or provider."""
from pathlib import Path
import json
from tempfile import TemporaryDirectory

from xuanzhi.kernel import Store


def drill():
    with TemporaryDirectory() as tmp, Store(Path(tmp) / "work.db", clock=lambda: 201) as db:
        for i in range(120):
            task = f"job-{i:03d}"
            db.create(task, "synthetic", key=task + ":create")
            for revision, step in enumerate(("intake", "planning", "planned", "waiting_resource"), 1):
                proof = dict(reason="quota_window", scope=f"account-{i % 3}:model",
                             reset_at_s=200, checkpoint_ref=f"local:{task}",
                             opt_in=True, effect="not_started")
                db.transition(task, step, expected=revision, key=f"{task}:{step}",
                              evidence=proof if revision == 4 else {})
        result = db.resume_plan(limit=150)
        due = {i["task_id"]: i["scope"] for i in result["items"] if i["action"] == "check_quota"}
        groups = result.get("quota_checks", [{"scope": s, "task_ids": [t]} for t, s in due.items()])
        mapping = [(t, g["scope"]) for g in groups for t in g["task_ids"]]
        assert len(mapping) == len(due) == 120 and dict(mapping) == due
        assert all(db.lease(t)["state"] == "unmanaged" for t in due)
        return dict(workflow=result["workflow_version"], pending=len(mapping),
                    suggested_checks=len(groups), started=0)


if __name__ == "__main__":
    print(json.dumps(drill()))
