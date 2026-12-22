"""A page too large for one answer ends early; the group tree stays and paging covers every entry."""
from test_smart_lists import SkillCase


class ReadTreeBudgetTests(SkillCase):
    def test_large_registered_read_keeps_group_structure_and_pages_entries(self):
        groups = self.make_tree()
        # A quote takes two characters in the answer and four in the envelope around it.
        self.ok('add', group='Home / Groceries', request_id='tree-budget',
                items=[{'text': f'Entry {i}', 'description': '"' * 3000} for i in range(60)])
        result = self.answer('read', limit=100)
        self.assertEqual({g['id'] for g in result['groups']}, set(groups.values()))
        self.assertTrue(result['truncated'])
        first = result['next_offset']
        self.assertGreater(first, 30)
        self.assertLess(first, 60)
        self.assertEqual(self.answer('read', limit=first + 1)['next_offset'], first, 'a page holds all that fits')
        self.assertEqual(len(self.answer('read', limit=first - 1)['entries']), first - 1, 'and is not cut when it fits')
        ids = [e['id'] for e in result['entries']]
        while result['truncated']:
            result = self.answer('read', limit=100, offset=result['next_offset'])
            ids += [e['id'] for e in result['entries']]
        self.assertEqual((len(ids), len(set(ids)), result['next_offset']), (60, 60, 60))
