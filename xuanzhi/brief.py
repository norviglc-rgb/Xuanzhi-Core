"""Generate a human briefing from one snapshot; no LLM or network calls."""

from collections import Counter
from html import escape
import unicodedata

# A failed task can be replanned: grouping it under "done" hides useful work.
GROUPS = (
    ("attention", "需要处理", {"blocked", "stalled", "failed", "escalating", "replanning"}),
    ("review", "待审核或审批", {"waiting_review", "waiting_approval"}),
    ("waiting", "等待条件", {"waiting_external", "waiting_user", "waiting_resource", "paused"}),
    ("active", "推进中", {"created", "intake", "planning", "planned", "running"}),
    ("settled", "已收尾", {"completed", "cancelled", "archived", "cooldown"}),
    ("other", "其他状态", set()),
)


def build_brief(store):
    """One list_tasks call = one consistent task snapshot; never access the network."""
    snapshots = store.list_tasks()
    groups = {key: [] for key, _, _ in GROUPS}
    counts = Counter()
    for row in snapshots:
        state = row["state"]
        group = next((key for key, _, states in GROUPS if state in states), "other")
        counts[state] += 1
        groups[group].append({key: row[key] for key in ("task_id", "title", "state", "revision", "updated_at")})
    for rows in groups.values():
        rows.sort(key=lambda x: x["task_id"])
    return {
        "schema_version": 1,
        "total": len(snapshots),
        "by_state": dict(sorted(counts.items())),
        "groups": groups,
    }


def _literal(value):
    # Titles are data, not links, inline HTML, Markdown images or bidi instructions.
    flat = " ".join(str(value).split())
    plain = "".join("�" if unicodedata.category(c) in {"Cc", "Cf"} else c for c in flat)
    return "".join("\\" + c if c in r"\`*_{}[]()#+-.!|~" else c for c in escape(plain, quote=False))


def render_markdown(brief):
    """Render without external assets, timestamps from wall clock, or file writes."""
    lines = ["# 玄织 · 任务简报", "", f"任务总数：{brief['total']}。数据来自当前账本快照。"]
    if not brief["total"]:
        lines.extend(["", "当前没有任务。"])
    for key, label, _ in GROUPS:
        rows = brief["groups"][key]
        if not rows:
            continue
        lines.extend(["", f"## {label}（{len(rows)}）", ""])
        for row in rows:
            lines.append(
                "- {title} · {task} · {state} · v{rev} · {updated}".format(
                    title=_literal(row["title"]),
                    task=_literal(row["task_id"]),
                    state=_literal(row["state"]),
                    rev=_literal(row["revision"]),
                    updated=_literal(row["updated_at"]),
                )
            )
    return "\n".join(lines) + "\n"
