import unittest
from xuanzhi.handoff import render_markdown


class HandoffViewTests(unittest.TestCase):
    @staticmethod
    def packet():
        return {
            "schema_version": 1, "task": {"task_id": "T-1", "title": "核查!\n# <img>", "revision": 2, "state": "waiting_review"},
            "integrity": {"ok": True, "revision": 2, "event_count": 2, "head_hash": "a" * 64},
            "omitted_events": 1, "next": [{"state": "completed", "requires": {"review_state": "review_passed", "evidence_ref": "<nonempty>"}}],
            "recent_events": [{"revision": 2, "state": "waiting_review", "actor": "worker\u202e", "at": "2026-01-02T03:04:05Z", "evidence": {"evidence_ref": "![a](x)"}}],
        }

    def test_shows_gap_proof_and_evidence_as_inert_data(self):
        text = render_markdown(self.packet())
        for phrase in ("更早的 1 条", "需要评审通过及证据引用", "共 2 个事件", "外部报告是否属实", "等待评审", "证据引用", "a" * 64):
            self.assertIn(phrase, text)
        for unsafe in ("\n# <", "<img>", "![a](x)", "\u202e"):
            self.assertNotIn(unsafe, text)

    def test_managed_packet_exposes_fence_without_turning_identity_into_markup(self):
        packet = self.packet()
        packet["lease"] = dict(state="active", owner="<img>", fence=7)
        text = render_markdown(packet)
        self.assertIn("正在持有", text)
        self.assertIn("代数：7", text)
        self.assertNotIn("<img>", text)
        self.assertNotIn("认领：", render_markdown(self.packet()))

    def test_terminal_packet_offers_no_rerun(self):
        packet = self.packet()
        packet["next"] = []
        packet["task"]["state"] = "archived"
        packet["omitted_events"] = 0
        text = render_markdown(packet)
        self.assertIn("没有合法后继", text)
        self.assertNotIn("更早的", text)
