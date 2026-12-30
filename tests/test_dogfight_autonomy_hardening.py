"""Local regression gates for dogfight autonomy and session isolation."""
import re
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from server import hive_db
from server.dogfight import agree_proposal, verify_dogfight
from server.mcp_server import AgoraService, _resolve_safe_workspace_root
from server.permissions import PermissionErrorAgora, resolve_effective_permissions
from server.providers import opencodex_adapter as oc
from server.providers.base import models_match
from server.providers.registry import AutonomousSessionRunner
from server.topology import compute_wakeup_plan


MODEL = 'gpt-6.3-astra'


class TestOpenCodex(unittest.TestCase):
    def test_catalog_binding(self):
        fast = MODEL + '--fast'
        match = oc._opencodex_models_match
        self.assertTrue(match(fast, MODEL, {fast}))
        self.assertFalse(match(fast, MODEL, {MODEL}))
        self.assertFalse(match(MODEL + '--unknown', MODEL, None))
        self.assertFalse(match(MODEL, MODEL + '-mini', None))
        self.assertFalse(models_match(fast, MODEL))

    def test_tool_depth_receipt(self):
        def reply(method, url, **kwargs):
            if method == 'GET':
                return 200, {'data': [{'id': MODEL}]}
            call = {'type': 'function_call', 'call_id': str(uuid4()),
                    'name': 'read_file', 'arguments': '{"path":"example.txt"}'}
            return 200, {'model': MODEL, 'output': [call], 'status': 'completed'}

        with tempfile.TemporaryDirectory() as tmp, patch.object(oc, '_http_json', side_effect=reply) as http:
            res = oc.OpenCodexAdapter().run_turn(
                model_id=MODEL, system_prompt='Test', user_prompt='Read example.txt',
                effort='medium', permissions={'workspace_read': True}, workspace_root=tmp,
                session_handle='', config={}, receipts_dir=Path(tmp) / 'receipts')
            self.assertFalse(res.ok)
            self.assertIn('TOOL_DEPTH_EXHAUSTED', res.error)
            self.assertGreaterEqual(http.call_count, 6)
            self.assertEqual(len(res.receipt_sha256), 64)
            self.assertTrue(Path(res.receipt_path).is_file())

    def test_workspace_denied(self):
        plugin = Path(oc.__file__).resolve().parents[2]
        data = hive_db.get_default_data_dir()
        for root in ('', plugin, plugin / 'server', data, data / 'receipts'):
            self.assertEqual(_resolve_safe_workspace_root(str(root)), '')
            result = oc._execute_local_tool('read_file', {'path': 'mcp_server.py'}, root, {'workspace_read': True})
            self.assertRegex(result, r'^ERROR:.*(not authorized|disabled|plugin)')


class TestDogfight(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.svc = AgoraService(tmp.name)
        self.handles = {f'n{i}': str(uuid4()) for i in range(3)}
        self.db = hive_db.connect_db(self.svc.db_path)
        self.addCleanup(self.db.close)

    def bootstrap(self, limit=6):
        clusters = []
        for i in range(3):
            members = [
                {'agent_id': f'e{i}', 'display_name': f'External {i}', 'role': 'worker',
                 'provider_id': 'opencodex', 'model_id': MODEL},
                {'agent_id': f'n{i}', 'display_name': f'Native {i}', 'role': 'worker',
                 'provider_id': 'agy-native', 'model_id': 'gemini-helium-high',
                 'runtime_handle': self.handles[f'n{i}']},
            ]
            clusters.append({'cluster_id': f'c{i}', 'name': f'Faction {i}',
                             'teams': [{'team_id': f't{i}', 'name': f'Team {i}', 'members': members}]})
        result = self.svc.call_tool('agora_session_bootstrap', {
            'title': 'Debate', 'preset': 'dogfight', 'clusters': clusters,
            'skip_model_check': True, 'max_mentions_per_post': limit,
            'max_concurrent_active': 6, 'start_autonomous': False,
        })['structuredContent']
        return result.get('session_id') or result['session']['session_id']

    def sql(self, query, *args):
        with self.db:
            return [tuple(row) for row in self.db.execute(query, args)]

    def post(self, body, **combat):
        params = {'session_id': self.sid, 'author_kind': 'agent', 'author_agent_id': 'e0',
                  'channel': '#public', 'body': body}
        if combat:
            params['combat'] = combat
        self.svc.call_tool('agora_post', params)
        return self.sql('SELECT max(seq) FROM posts WHERE session_id=? AND author_agent_id=?', self.sid, 'e0')[0][0]

    def mentions(self, seq):
        return self.sql("SELECT target_agent_id, mention_kind FROM mentions WHERE session_id=? AND post_seq=? AND status='unread' ORDER BY target_agent_id", self.sid, seq)

    def vote(self, agent, seq, withdraw=False):
        with self.db:
            return agree_proposal(self.db, session_id=self.sid, agent_id=agent,
                                  proposal_seq=seq, caller_agent_id=agent, withdraw=withdraw)

    def test_exact_and_combat_targets(self):
        self.sid = self.bootstrap()
        self.sql("UPDATE agents SET display_name='n1' WHERE agent_id='n2'")
        self.assertEqual([a for a, _ in self.mentions(self.post('Reply @n1'))], ['n1'])
        self.assertEqual(self.mentions(self.post('Reply @Native')), [])
        seq = self.post('Challenge one', action='attack', target_agent_id='n1')
        self.assertEqual(self.mentions(seq), [('n1', 'combat_target')])
        seq = self.post('Challenge faction', action='attack', target_cluster_id='c2')
        self.assertEqual(self.mentions(seq), [('e2', 'combat_target'), ('n2', 'combat_target')])

    def test_proposal_obligations_and_status(self):
        self.sid = self.bootstrap(1)
        self.sql("UPDATE agents SET runtime_handle='' WHERE agent_id='n2'")
        self.sql("UPDATE agents SET permissions_json=? WHERE agent_id='e0'", '{"board_mention_all":false}')
        self.assertFalse(self.permissions(self.sid)['board_mention_all'])
        seq = self.post('Adopt plan A', action='proposal')
        self.assertEqual(self.mentions(seq), [(a, 'proposal') for a in ('e1', 'e2', 'n0', 'n1', 'n2')])
        self.vote('e0', seq)
        result = self.svc.call_tool('agora_autonomous_status', {
            'session_id': self.sid, 'include_wakeups': True, 'include_dogfight': True})
        text = result['content'][0]['text']
        self.assertIn('Session: status=', text)
        self.assertIn('pending_voters=', text)
        for aid in ('n0', 'n1'):
            self.assertIn(f'- agy wakeup: agent={aid} handle={self.handles[aid]}', text)
        self.assertIn('- alert: missing_runtime_handle agent=n2', text)
        self.assertNotIn('- agy wakeup: agent=n2', text)

    def test_vote_and_withdraw(self):
        self.sid = self.bootstrap()
        a = self.post('Plan A', action='proposal')
        for i in range(5):
            result = self.vote('e1', a)
            if i:
                self.assertFalse(result['changed'])
                self.assertTrue(result['already_agreed'])
        self.assertEqual(self.sql('SELECT proposal_seq FROM dogfight_agreements'), [(a,)])
        self.assertEqual(self.sql("SELECT count(*) FROM posts WHERE body LIKE '[AGREE]%'"), [(1,)])
        b = self.post('Plan B', action='proposal')
        self.vote('e1', b)
        for mismatch in (a, 0, -1):
            with self.assertRaisesRegex(ValueError, 'PROPOSAL_MISMATCH'):
                self.vote('e1', mismatch, True)
        self.assertEqual(self.sql('SELECT proposal_seq FROM dogfight_agreements'), [(b,)])
        self.vote('e1', None, True)
        with self.assertRaisesRegex(ValueError, 'NO_ACTIVE_AGREEMENT'):
            self.vote('e1', b, True)

    def run_until_stop(self, reason, nudges, *, noisy=False, keep_mentions=False):
        if not keep_mentions:
            self.sql('DELETE FROM mentions WHERE session_id=?', self.sid)
        registry = Mock()
        registry._adapters = {}
        registry._probe_provider_ids_parallel.return_value = {}
        registry.dispatch_one_external_agent.return_value = {'ok': True, 'agent_id': 'e0'}
        runner = AutonomousSessionRunner(registry, self.svc.db_path, self.root / 'receipts',
                                         self.sid, max_idle_nudges=2, native_wait_timeout_sec=0.15,
                                         max_runtime_sec=5)
        # Shorten production polling floors for the local loop only.
        runner.idle_nudge_sec = 0.03
        runner.poll_interval_sec = 0.01
        if noisy:
            def noisy_plan(conn, sid):
                conn.execute("INSERT INTO posts(session_id, body, created_at) VALUES (?, 'noise', CURRENT_TIMESTAMP)", (sid,))
                plan = compute_wakeup_plan(conn, sid)
                # A normal delivery between nudges must not replenish the nudge budget.
                if nudges and runner.turns_completed == 1 and registry.dispatch_one_external_agent.call_count == 1:
                    plan['external_wakeups'].append({'target_agent_id': 'e0', 'provider_id': 'opencodex'})
                return plan

            hook = patch('server.topology.compute_wakeup_plan', side_effect=noisy_plan)
            ticks = hook.start()
            self.addCleanup(hook.stop)
        runner.start()
        try:
            runner._thread.join(7)
            self.assertFalse(runner._thread.is_alive())
            self.assertEqual(runner.stopped_reason, reason)
            self.assertEqual(runner.consecutive_nudges, nudges)
            if noisy:
                self.assertGreater(ticks.call_count, 1)
            extra_delivery = int(noisy and nudges > 0)
            self.assertEqual(registry.dispatch_one_external_agent.call_count, nudges + extra_delivery)
        finally:
            runner.stop()
            runner._thread.join(5)

    def test_native_voter_breaker(self):
        self.sid = self.bootstrap()
        seq = self.post('Plan A', action='proposal')
        for aid in ('e0', 'e1', 'e2'):
            self.vote(aid, seq)
        self.run_until_stop('BLOCKED_ON_NATIVE_VOTERS', 0)

    def test_idle_breaker(self):
        self.sid = self.bootstrap()
        self.run_until_stop('STALLED_NO_PROGRESS', 2)

    def test_competing_proposals_with_native_wait_noise(self):
        self.sid = self.bootstrap()
        a = self.post('Plan A', action='proposal')
        for aid in ('e0', 'e1', 'e2'):
            self.vote(aid, a)
        b = self.post('Plan B', action='proposal')
        self.assertGreater(b, a)
        self.vote('n0', b)
        status = verify_dogfight(self.db, self.sid)
        self.assertEqual(status['leading_proposal_seq'], a)
        self.assertEqual(status['pending_voters'], ['n0', 'n1', 'n2'])
        plan = compute_wakeup_plan(self.db, self.sid)
        self.assertEqual(plan['leading_proposal_seq'], a)
        self.assertEqual(plan['external_wakeups'], [])
        self.assertEqual({w['target_agent_id']: w['proposal_seq'] for w in plan['agy_native_wakeups']},
                         {'n0': a, 'n1': a, 'n2': a})
        self.run_until_stop('BLOCKED_ON_NATIVE_VOTERS', 0, noisy=True, keep_mentions=True)

    def test_idle_breaker_with_post_noise_and_delivery(self):
        self.sid = self.bootstrap()
        self.run_until_stop('STALLED_NO_PROGRESS', 2, noisy=True)

    def test_sustained_non_progress_wakeup_chatter_hits_stall_breaker(self):
        self.sid = self.bootstrap()
        registry = Mock()
        registry._adapters = {}

        def chatter(author, target):
            result = self.svc.call_tool('agora_post', {
                'session_id': self.sid, 'author_kind': 'agent', 'author_agent_id': author,
                'channel': '#public', 'body': f'Chatter {uuid4()} @{target}',
            })
            self.assertFalse(result.get('isError'), result)

        chatter('e2', 'e0')
        self.assertEqual(self.sql("SELECT target_agent_id FROM mentions WHERE session_id=? AND status='unread'",
                                  self.sid), [('e0',)])

        def dispatch(db_path, sid, aid, receipts_dir, **kwargs):
            with closing(hive_db.connect_db(db_path)) as conn, conn:
                conn.execute("UPDATE mentions SET status='read', acknowledged_at=CURRENT_TIMESTAMP "
                             "WHERE session_id=? AND target_agent_id=? AND status='unread'", (sid, aid))
            chatter(aid, f'e{(int(aid[1:]) + 1) % 3}')
            return {'ok': True, 'agent_id': aid}

        registry.dispatch_one_external_agent.side_effect = dispatch
        runner = AutonomousSessionRunner(registry, self.svc.db_path, self.root / 'receipts',
                                         self.sid, no_progress_timeout_sec=0.2, max_runtime_sec=5)
        runner.poll_interval_sec = 0.01
        runner.idle_nudge_sec = 0.03
        runner.start()
        try:
            runner._thread.join(7)
            self.assertFalse(runner._thread.is_alive())
            self.assertEqual(runner.stopped_reason, 'STALLED_NO_PROGRESS')
            self.assertGreaterEqual(registry.dispatch_one_external_agent.call_count, 2)
            self.assertEqual(runner.turns_failed, 0)
            self.assertEqual(runner.consecutive_nudges, 0)
        finally:
            runner.stop()
            runner._thread.join(5)

    def test_slot_priority_and_lru(self):
        self.sid = self.bootstrap()
        self.post('Reply @n0 @n1')
        self.sql("UPDATE agents SET runtime_handle='' WHERE agent_id='n0'")
        self.sql("UPDATE agents SET runtime_handle='h1' WHERE agent_id='n1'")
        plan = compute_wakeup_plan(self.db, self.sid)
        self.assertEqual({w['target_agent_id']: w['delivery_ready'] for w in plan['agy_native_wakeups']},
                         {'n0': False, 'n1': True})
        self.sql('UPDATE sessions SET max_concurrent_active=1')
        plan = compute_wakeup_plan(self.db, self.sid)
        self.assertEqual([w['runtime_handle'] for w in plan['agy_native_wakeups']], ['h1'])
        self.assertIn({'kind': 'missing_runtime_handle', 'agent_id': 'n0'}, plan['alerts'])
        self.sql("UPDATE agents SET runtime_handle='h0' WHERE agent_id='n0'")
        for i, expected in enumerate(('n0', 'n1', 'n0', 'n1')):
            plan = compute_wakeup_plan(self.db, self.sid)
            self.assertEqual([w['target_agent_id'] for w in plan['agy_native_wakeups']], [expected])
            self.sql('UPDATE agents SET last_woken_at=? WHERE agent_id=?', f'2020-01-01T00:00:0{i}Z', expected)

    def test_zero_mentions(self):
        self.sid = self.bootstrap(0)
        self.assertEqual(self.mentions(self.post('Reply @n0 @agent:n1')), [])

    def permissions(self, sid):
        return resolve_effective_permissions(self.db, 'e0', session_id=sid)['effective']

    def update_model(self, model):
        with patch.object(self.svc.registry, 'assert_model_available', return_value={}):
            return self.svc.call_tool('agora_agent_update', {'session_id': self.sid, 'agent_id': 'e0',
                                                              'updates': {'model_id': model}})

    def test_session_isolation_and_model_recovery(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(self.bootstrap, (6, 6))
        self.assertNotEqual(first, second)
        self.sid = first
        for sid in (first, second):
            self.assertEqual(self.sql("SELECT cluster_id,team_id FROM agents WHERE session_id=? AND agent_id='e0'", sid), [('c0', 't0')])
        self.sql("UPDATE agents SET permissions_json=? WHERE session_id=? AND agent_id='e0'", '{"board_post":false}', second)
        self.assertFalse(self.permissions(second)['board_post'])
        self.assertTrue(self.permissions(first)['board_post'])
        with self.assertRaisesRegex(PermissionErrorAgora, 'Ambiguous agent'):
            resolve_effective_permissions(self.db, 'e0')
        self.update_model(MODEL + '--fast')
        self.assertEqual(dict(self.sql("SELECT session_id, model_id FROM agents WHERE agent_id='e0'")),
                         {first: MODEL + '--fast', second: MODEL})
        self.assertEqual([a for a, _ in self.mentions(self.post('Hello @n0'))], ['n0'])
        self.assertEqual(self.sql('SELECT count(*) FROM mentions WHERE session_id=?', second), [(0,)])
        bad = self.update_model(MODEL)
        self.assertTrue(bad['isError'])
        self.assertEqual(self.sql("SELECT model_id FROM agents WHERE session_id=? AND agent_id='e0'", first), [(MODEL + '--fast',)])

    def test_legacy_session_keys(self):
        self.sid = self.bootstrap()
        seq = self.post('Keep this @n0')
        path = self.root / 'legacy.sqlite'
        schema = hive_db.SCHEMA_SQL
        keys = {'agents': 'agent_id', 'clusters': 'cluster_id', 'teams': 'team_id'}
        for table, key in keys.items():
            schema = schema.replace(f'PRIMARY KEY (session_id, {key})', f'PRIMARY KEY ({key})')
            schema = re.sub(rf'FOREIGN KEY \(session_id, (\w+)\) REFERENCES {table}\(session_id, {key}\)',
                            rf'FOREIGN KEY (\1) REFERENCES {table}({key})', schema)
        with closing(sqlite3.connect(path)) as legacy, legacy:
            legacy.executescript(schema)
            legacy.execute('ATTACH DATABASE ? AS src', (str(self.svc.db_path),))
            for table in ('sessions', 'clusters', 'teams', 'agents', 'posts', 'mentions'):
                columns = ','.join(row[1] for row in legacy.execute(f'PRAGMA main.table_info({table})'))
                legacy.execute(f'INSERT INTO main.{table} ({columns}) SELECT {columns} FROM src.{table}')
            self.assertEqual([r[1] for r in legacy.execute('PRAGMA table_info(agents)') if r[5]], ['agent_id'])
        hive_db.init_db(path)
        with closing(sqlite3.connect(path)) as migrated:
            for table, key in keys.items():
                info = migrated.execute(f'PRAGMA table_info({table})')
                self.assertEqual({r[1]: r[5] for r in info if r[5]}, {'session_id': 1, key: 2})
                self.assertEqual(migrated.execute(f'SELECT count(*) FROM {table}').fetchone(),
                                 self.sql(f'SELECT count(*) FROM {table}')[0])
            self.assertEqual(migrated.execute('SELECT body FROM posts WHERE seq=?', (seq,)).fetchone(), ('Keep this @n0',))
            self.assertEqual(migrated.execute('SELECT target_agent_id FROM mentions WHERE post_seq=?', (seq,)).fetchall(), [('n0',)])
            self.assertEqual(migrated.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            self.assertEqual(migrated.execute('PRAGMA foreign_key_check').fetchall(), [])


if __name__ == '__main__':
    unittest.main()
