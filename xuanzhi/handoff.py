"""Human-readable view of an atomically verified handoff packet."""
from .brief import _literal

_LABELS = {
    "created": "已创建", "intake": "受理", "planning": "规划中", "planned": "已规划",
    "running": "进行中", "waiting_review": "等待评审", "waiting_approval": "等待审批",
    "waiting_external": "等待外部条件", "waiting_user": "等待用户", "waiting_resource": "等待资源",
    "paused": "已暂停", "blocked": "有阻塞", "stalled": "推进停滞", "replanning": "重新规划",
    "escalating": "已升级处理", "completed": "已完成", "failed": "已失败",
    "cancelled": "已取消", "archived": "已归档", "cooldown": "冷静期",
}
_PROOFS = {
    "review_passed": "评审通过", "review_failed": "评审未通过", "review_conflicted": "评审结论冲突",
    "approval_granted": "审批通过", "approval_rejected": "审批拒绝", "approval_escalated": "审批已升级",
}


def _state(value):
    return _LABELS.get(value, _literal(value))


def render_markdown(packet):
    """Render data only; never render embedded evidence HTML, image syntax or directives."""
    task = packet["task"]
    proof = packet["integrity"]
    lines = ["# 玄织 · 任务交接", "", f"**{_literal(task['title'])}**", "",
             f"任务：{_literal(task['task_id'])}　状态：{_state(task['state'])}　版本：{task['revision']}",
             "", "## 接下来可以做什么", ""]
    lease = packet.get("lease")
    if lease:
        labels = {"active":"正在持有", "expired":"已到期", "released":"已释放"}
        lines.extend([
            f"认领：{labels.get(lease['state'], _literal(lease['state']))}；持有者：{_literal(lease['owner'])}；代数：{lease['fence']}。",
            "已认领管理的任务，只有当前有效持有者可以用匹配代数提交新的状态写入。", "",
        ])
    for option in packet["next"]:
        requires = option["requires"]
        value = requires.get("review_state") or requires.get("approval_state")
        note = f"；需要{_PROOFS.get(value, _literal(value))}及证据引用" if value else ""
        lines.append(f"- {_state(option['state'])}（{_literal(option['state'])}）{note}")
    if not packet["next"]:
        lines.append("当前状态没有合法后继，不需要再派发。")
    lines += ["", "这些是允许的选项，不是已执行的操作。", "", "## 最近发生了什么", ""]
    if packet["omitted_events"]:
        lines.append(f"更早的 {packet['omitted_events']} 条未展开，但已参与完整性校验。")
        lines.append("")
    for event in packet["recent_events"]:
        evidence = event["evidence"].get("evidence_ref")
        detail = f"；证据引用：{_literal(evidence)}" if evidence else ""
        lines.append(f"- v{event['revision']} · {_state(event['state'])} · {_literal(event['actor'])} · {_literal(event['at'])}{detail}")
    lines += ["", "## 核验依据", "",
              f"账本历史、命令回执与当前快照一致，共 {proof['event_count']} 个事件。末次事件 SHA-256：",
              f"`{proof['head_hash']}`", "",
              "校验仅证明账本内部一致；外部报告是否属实、操作者身份是否可信，需由接手方另行核对。"]
    return "\n".join(lines) + "\n"
