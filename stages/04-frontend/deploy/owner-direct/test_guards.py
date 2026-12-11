"""Classification of snapshot-vs-commit differences.

The guard decides whether a release may proceed, so the interesting cases are the
negative ones: a guarded file that changed, disappeared or appeared must block; a
non-guarded one must not; a declared exception has to carry its reason and stop
being an exception once the difference is gone.
"""
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import guards

A = 'a' * 64
B = 'b' * 64
VIEW = 'stages/04-frontend/src/views/OverviewView.vue'
SCRIPT = 'stages/04-frontend/deploy/backup.sh'
NGINX = 'stages/04-frontend/deploy/nginx.conf'


class GuardedPathTests(unittest.TestCase):
    def test_source_tree_is_guarded(self):
        self.assertTrue(guards.guarded(VIEW))

    def test_nginx_conf_is_guarded(self):
        self.assertTrue(guards.guarded(NGINX))

    def test_deploy_scripts_are_not_guarded(self):
        self.assertFalse(guards.guarded(SCRIPT))

    def test_other_stages_are_not_guarded(self):
        self.assertFalse(guards.guarded('stages/02-backend/internal/api/server.go'))

    def test_exact_entry_matches_without_trailing_slash(self):
        self.assertTrue(guards.guarded('stages/04-frontend/index.html'))

    def test_similar_prefix_is_not_a_match(self):
        self.assertFalse(guards.guarded('stages/04-frontend/src-old/x.vue'))


class ClassifyTests(unittest.TestCase):
    def test_identical_trees_report_nothing(self):
        report = guards.classify({VIEW: A, SCRIPT: A}, {VIEW: A, SCRIPT: A})
        self.assertTrue(report['ok'])
        self.assertEqual(report['counts']['blocking'], 0)
        self.assertEqual(report['informational'], [])

    def test_changed_guarded_file_blocks(self):
        report = guards.classify({VIEW: A}, {VIEW: B})
        self.assertFalse(report['ok'])
        self.assertEqual(report['blocking'][0]['kind'], 'changed')
        self.assertEqual(report['blocking'][0]['path'], VIEW)

    def test_missing_guarded_file_blocks(self):
        report = guards.classify({VIEW: A}, {})
        self.assertFalse(report['ok'])
        self.assertEqual(report['blocking'][0]['kind'], 'missing')

    def test_extra_guarded_file_blocks(self):
        report = guards.classify({}, {VIEW: A})
        self.assertFalse(report['ok'])
        self.assertEqual(report['blocking'][0]['kind'], 'extra')

    def test_changed_deploy_script_is_only_informational(self):
        report = guards.classify({SCRIPT: A}, {SCRIPT: B})
        self.assertTrue(report['ok'])
        self.assertEqual(report['counts']['informational'], 1)

    def test_missing_deploy_script_is_only_informational(self):
        report = guards.classify({SCRIPT: A}, {})
        self.assertTrue(report['ok'])
        self.assertEqual(report['informational'][0]['kind'], 'missing')

    def test_declared_exception_is_tolerated_with_its_reason(self):
        report = guards.classify({VIEW: A}, {VIEW: B},
                                 accepted={VIEW: '演示口令内联，HEAD 改为构建期注入'})
        self.assertTrue(report['ok'])
        self.assertEqual(report['accepted'][0]['path'], VIEW)
        self.assertIn('构建期注入', report['accepted'][0]['reason'])

    def test_exception_that_no_longer_applies_is_reported_stale(self):
        report = guards.classify({VIEW: A}, {VIEW: A}, accepted={VIEW: 'old'})
        self.assertTrue(report['ok'])
        self.assertEqual([row['path'] for row in report['stale_acceptance']], [VIEW])

    def test_exception_on_an_unguarded_path_does_not_hide_it(self):
        report = guards.classify({SCRIPT: A}, {SCRIPT: B}, accepted={SCRIPT: 'tolerated'})
        self.assertEqual(report['accepted'], [])
        self.assertEqual(report['counts']['informational'], 1)

    def test_custom_must_match_replaces_the_default(self):
        report = guards.classify({SCRIPT: A}, {SCRIPT: B}, must_match=(SCRIPT,))
        self.assertFalse(report['ok'])

    def test_invalid_digest_blocks(self):
        report = guards.classify({VIEW: 'not-a-digest'}, {VIEW: 'not-a-digest'})
        self.assertFalse(report['ok'])
        self.assertEqual(report['blocking'][0]['kind'], 'invalid_digest')

    def test_every_difference_appears_once_and_each_list_is_sorted(self):
        report = guards.classify({VIEW: A, SCRIPT: A, NGINX: A},
                                 {VIEW: B, SCRIPT: B, NGINX: B})
        blocking = [row['path'] for row in report['blocking']]
        informational = [row['path'] for row in report['informational']]
        self.assertEqual(blocking, sorted(blocking))
        self.assertEqual(informational, sorted(informational))
        self.assertEqual(blocking, [NGINX, VIEW])
        self.assertEqual(informational, [SCRIPT])
        self.assertEqual(sorted(blocking + informational), sorted([VIEW, SCRIPT, NGINX]))

    def test_counts_match_the_lists(self):
        report = guards.classify({VIEW: A, SCRIPT: A}, {VIEW: B, SCRIPT: B})
        self.assertEqual(report['counts']['blocking'], len(report['blocking']))
        self.assertEqual(report['counts']['informational'], len(report['informational']))
        self.assertEqual(report['counts']['expected'], 2)
        self.assertEqual(report['counts']['actual'], 2)


class DefaultMustMatchTests(unittest.TestCase):
    def test_frontend_batch_guards_only_the_frontend_tree(self):
        entries = guards.default_must_match(['frontend'])
        self.assertIn('stages/04-frontend/src/', entries)
        self.assertNotIn('stages/02-backend/', entries)

    def test_api_batch_guards_the_go_tree(self):
        entries = guards.default_must_match(['api'])
        self.assertTrue(guards.guarded('stages/02-backend/cmd/x/main.go', entries))

    def test_api_batch_does_not_guard_the_frontend(self):
        entries = guards.default_must_match(['api'])
        self.assertFalse(guards.guarded(VIEW, entries))

    def test_ops_agent_guards_its_two_dependencies(self):
        entries = guards.default_must_match(['ops-agent'])
        for path in ('stages/09-ops-agent/x.py', 'stages/08-agent-rag/y.py',
                     'stages/10-security-agent/z.py'):
            self.assertTrue(guards.guarded(path, entries), path)

    def test_unknown_service_falls_back_to_the_frontend_set(self):
        self.assertEqual(guards.default_must_match(['prometheus']),
                         guards.default_must_match(['frontend']))

    def test_entries_are_deduplicated_and_ordered(self):
        entries = guards.default_must_match(['security-agent', 'ops-agent'])
        self.assertEqual(len(entries), len(set(entries)))
        self.assertEqual(list(entries), sorted(entries))


class DescribeTests(unittest.TestCase):
    def test_summary_names_the_blocking_files(self):
        line = guards.describe(guards.classify({VIEW: A}, {VIEW: B}))
        self.assertIn('blocking=1', line)
        self.assertIn('changed:' + VIEW, line)

    def test_stale_acceptance_is_mentioned(self):
        line = guards.describe(guards.classify({VIEW: A}, {VIEW: A}, accepted={VIEW: 'old'}))
        self.assertIn('stale_acceptance=1', line)


if __name__ == '__main__':
    unittest.main()
