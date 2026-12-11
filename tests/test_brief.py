import unittest

from xuanzhi.brief import GROUPS, build_brief, render_markdown


class Tasks:
    def __init__(self, states=()):
        self.calls = 0
        self.rows = [
            dict(task_id=f't-{i}', state=s, title=f'Task {i}', revision=1, updated_at='2026-01-01T00:00:00Z')
            for i, s in enumerate(states)
        ]

    def list_tasks(self):
        self.calls += 1
        return list(reversed(self.rows))


class BriefingTests(unittest.TestCase):
    def test_single_snapshot_and_complete_partition(self):
        states = [s for _, _, group in GROUPS for s in sorted(group)] + ['new_state']
        db = Tasks(states)
        report = build_brief(db)
        self.assertEqual(db.calls, 1)
        self.assertEqual(report['total'], len(states))
        self.assertEqual(report['by_state'], dict.fromkeys(states, 1))
        self.assertEqual(sum(map(len, report['groups'].values())), len(states))
        self.assertIn('failed', [x['state'] for x in report['groups']['attention']])
        self.assertEqual(report['groups']['other'][0]['state'], 'new_state')
        self.assertIn('其他状态', render_markdown(report))

    def test_never_render_user_html_images_or_bidi_instructions(self):
        db = Tasks(['intake'])
        db.rows[0]['title'] = "Hi\n# forged ![track](https://example.invalid/x) <img> \u202eabcd"
        output = render_markdown(build_brief(db))
        self.assertNotIn('\n# forged', output)
        self.assertNotIn('![track]', output)
        self.assertNotIn('<img>', output)
        self.assertNotIn('\u202e', output)
        self.assertIn('&lt;img&gt;', output)

    def test_empty(self):
        report = build_brief(Tasks())
        self.assertEqual(report['total'], 0)
        self.assertIn('当前没有任务', render_markdown(report))
