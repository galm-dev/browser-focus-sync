"""Three participants, synthetic records, no browser processes or network."""
import asyncio
import copy
import json
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import coordinator as c
import bfs_config


class ParticipantConfig(unittest.TestCase):
    def load(self, config, text, hostname='host-a'):
        config.write_text(text)
        with patch.dict(os.environ, {'BROWSER_FOCUS_SYNC_CONFIG': str(config)}), \
                patch('socket.gethostname', return_value=hostname):
            return runpy.run_path(bfs_config.__file__)

    def test_hostname_default_and_explicit_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.toml'
            loaded = self.load(config, '[sync]\nmultiparticipant=true\n', hostname='host-b')
            self.assertEqual(loaded['PARTICIPANT_ID'], 'host-b')
            loaded['validate_participant_config']()
            loaded = self.load(config, '[sync]\nparticipant_id="host-c"\n')
            self.assertEqual(loaded['PARTICIPANT_ID'], 'host-c')

    def test_no_participant_is_known_unless_the_configuration_lists_it(self):
        with tempfile.TemporaryDirectory() as directory:
            loaded = self.load(Path(directory) / 'config.toml', '[sync]\nmultiparticipant=true\n')
            self.assertEqual(loaded['PARTICIPANTS'], ())
            self.assertIsNone(loaded['COORDINATOR_ID'])

    def test_the_role_comes_from_the_configuration(self):
        cases = {
            '[sync]\nmultiparticipant=true\nrelay=true\nparticipants=["host-a","host-b"]\n': 'relay',
            '[sync]\nmultiparticipant=true\ncoordinator_id="host-a"\nparticipants=["host-a","host-b"]\n': 'coordinator',
            '[sync]\nmultiparticipant=true\ncoordinator_id="host-b"\n': 'participant',
            '[sync]\nmultiparticipant=true\n': 'participant',
        }
        with tempfile.TemporaryDirectory() as directory:
            for text, role in cases.items():
                loaded = self.load(Path(directory) / 'config.toml', text)
                loaded['validate_participant_config']()
                self.assertEqual(loaded['role'](), role, text)
            two_hosts = self.load(Path(directory) / 'config.toml', '')
            for platform, role in (('linux', 'coordinator'), ('darwin', 'agent')):
                with patch('sys.platform', platform):
                    self.assertEqual(two_hosts['role'](), role)

    def test_a_wrong_configuration_is_refused_as_a_configuration_error(self):
        cases = {
            '[sync]\nrelay=true\n': 'sync.relay requires',
            '[sync]\nmultiparticipant=true\nrelay=true\n': 'participants',
            '[sync]\nmultiparticipant=true\ncoordinator_id="host-a"\n': 'participants',
            '[sync]\nmultiparticipant=true\nparticipants=["host-b"]\n': 'must be one of host-b',
            '[sync]\nmultiparticipant=true\nparticipants=[]\n': 'non-empty list',
            '[sync]\nmultiparticipant=true\nallow_native_structure_sync=true\n': 'native Spaces Sync',
            '[sync]\nmultiparticipant=true\ncoordinator_id="host-a"\nparticipants=["host-a"]\n'
            '[mac]\nlinux_host="other"\n': 'reaches no other coordinator',
        }
        with tempfile.TemporaryDirectory() as directory:
            for text, message in cases.items():
                loaded = self.load(Path(directory) / 'config.toml', text)
                with self.assertRaisesRegex(loaded['ConfigError'], message, msg=text):
                    loaded['validate_participant_config']()
            with self.assertRaisesRegex(ValueError, 'not valid TOML'):
                self.load(Path(directory) / 'config.toml', '[sync\n')


class Participants(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.patches = [patch.object(c, 'STATE_DIR', root),
                        patch.object(c, 'STATE_FILE', root / 'state.json'),
                        patch.object(c.cfg, 'PARTICIPANTS', ('polaris', 'sirius', 'workstation', 'proto-sirius')),
                        patch.object(c.cfg, 'COORDINATOR_ID', 'sirius')]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.hub = c.ParticipantCoordinator()
        self.hub.read_linux_baseline = lambda: {'tabIds': ['t'], 'records': {'f': ['folder', 'd']}}
        self.hub.linux_twilight_identity = lambda: 'hub-process'
        self.hub.linux_outgoing = AsyncMock(side_effect=self.local)
        self.hub.apply_mac_changes = AsyncMock(return_value={'ok': True})
        self.hub.save_linux_active_baseline = AsyncMock(return_value=True)
        self.local_delta = c.Outgoing()
        self.local_delta.tab_ids = {'t'}
        self.local_delta.records = {'f': ['folder', 'd']}
        for name in ('polaris', 'workstation'):
            result = await self.call(name, 'participant-enroll', tabIds=['t'], records={'f': ['folder', 'd']})
            self.assertTrue(result['ok'])

    async def local(self):
        result = self.local_delta
        self.local_delta = copy.deepcopy(result)
        self.local_delta.closed = set()
        self.local_delta.tab_records = []
        self.local_delta.structure_records = []
        return result

    async def call(self, name, event='participant-exchange', **fields):
        return await self.hub.participant_event(dict(protocol=2, participantId=name, event=event, **fields))

    async def exchange(self, name, request, **fields):
        return await self.call(name, requestId=request, sameBrowser=True, **fields)

    async def ack(self, name, request):
        peer = self.hub.replicas[name]
        return await self.call(name, 'participant-ack', requestId=request,
                               tabIds=peer['tabIds'], baselineRecords=peer['records'])

    async def test_both_remotes_fanout_and_third_update_not_consumed(self):
        for source, target in [('polaris', 'workstation'), ('workstation', 'polaris')]:
            result = await self.exchange(source, source, openedTabRecords=[{'id': source}])
            self.assertTrue(result['ok'])
            self.assertTrue((await self.ack(source, source))['ok'])
            queue = self.hub.replicas[target]['queue']
            self.assertTrue(any({'id': source} in batch['openedTabRecords'] for batch in queue))
        self.assertEqual(self.hub.apply_mac_changes.await_count, 2)

    async def test_fourth_participant_keeps_existing_replicas_and_fanout(self):
        previous = copy.deepcopy(self.hub.replicas)
        self.assertTrue((await self.call('proto-sirius', 'participant-enroll',
                                       tabIds=['t'], records={'f': ['folder', 'd']}))['ok'])
        for name, state in previous.items():
            self.assertEqual(self.hub.replicas[name], state)
        self.assertTrue((await self.exchange('proto-sirius', 'new-host',
                                            openedTabRecords=[{'id': 'from-proto'}]))['ok'])
        self.assertTrue((await self.ack('proto-sirius', 'new-host'))['ok'])
        for name in ('polaris', 'workstation'):
            self.assertTrue(any({'id': 'from-proto'} in batch['openedTabRecords']
                                for batch in self.hub.replicas[name]['queue']))
        self.assertTrue((await self.exchange('polaris', 'back',
                                            openedTabRecords=[{'id': 'from-polaris'}]))['ok'])
        self.assertTrue(any({'id': 'from-polaris'} in batch['openedTabRecords']
                            for batch in self.hub.replicas['proto-sirius']['queue']))
        restarted = c.ParticipantCoordinator()
        self.assertEqual(restarted.replicas, self.hub.replicas)

    async def test_hub_to_both_structure_and_closures(self):
        self.local_delta.closed = {'t'}
        self.local_delta.structure_records = [{'id': 'f', 'op': 'update'}]
        response = await self.exchange('polaris', 'one')
        self.assertEqual(response['deliveries'][0]['closedTabIds'], ['t'])
        other = await self.exchange('workstation', 'two')
        self.assertEqual(other['deliveries'][0]['structureRecords'][0]['id'], 'f')

    async def test_offline_retry_restart_and_ack(self):
        first = await self.exchange('polaris', 'one', openedTabRecords=[{'id': 'new'}])
        replay = await self.exchange('polaris', 'one', openedTabRecords=[{'id': 'new'}])
        self.assertEqual(first, replay)
        self.assertEqual(self.hub.apply_mac_changes.await_count, 1)
        restarted = c.ParticipantCoordinator()
        self.assertEqual(restarted.replicas, self.hub.replicas)
        self.assertFalse((await self.exchange('polaris', 'two'))['ok'])
        self.assertFalse((await self.call('polaris', 'participant-ack', requestId='stale'))['ok'])
        self.assertTrue((await self.ack('polaris', 'one'))['ok'])
        self.assertTrue((await self.ack('polaris', 'one'))['ok'])

    async def test_hub_status_reports_the_commit_without_changing_state(self):
        before = copy.deepcopy(self.hub.replicas)
        status = await self.call('polaris', 'participant-status')
        self.assertEqual(status, {'ok': True, 'last': None, 'awaitingAck': False,
                                  'tabIds': ['t'], 'records': {'f': ['folder', 'd']}})
        self.assertEqual(self.hub.replicas, before)
        self.assertTrue((await self.exchange('polaris', 'one'))['ok'])
        status = await self.call('polaris', 'participant-status')
        self.assertEqual((status['last'], status['awaitingAck']), ('one', True))
        self.hub.apply_mac_changes.assert_not_awaited()

    async def test_identity_change_and_unobserved_closures_rejected(self):
        self.assertFalse((await self.exchange('polaris', 'one', closedTabIds=['unknown']))['ok'])
        self.assertFalse((await self.call('polaris', requestId='two', sameBrowser=False, closedTabIds=['t']))['ok'])
        self.assertFalse((await self.exchange('polaris', 'three', deletedStructureIds=['unknown']))['ok'])
        self.hub.apply_mac_changes.assert_not_awaited()

    async def test_failure_does_not_ack_and_blocks_restart(self):
        self.hub.apply_mac_changes.return_value = None
        self.assertFalse((await self.exchange('polaris', 'one', closedTabIds=['t']))['ok'])
        self.assertIsNone(self.hub.replicas['polaris']['last'])
        self.hub.save_linux_active_baseline.assert_not_awaited()
        restarted = c.ParticipantCoordinator()
        self.assertTrue(restarted.intent_file.exists())
        self.assertFalse((await restarted.participant_event(dict(protocol=2, participantId='polaris', event='participant-exchange', requestId='one')))['ok'])

    async def test_conflict_later_serialized_record_wins(self):
        self.local_delta.structure_records = [{'id': 'f', 'value': 'hub'}]
        result = await self.exchange('polaris', 'one', structureRecords=[{'id': 'f', 'value': 'peer'}])
        self.assertFalse(any(batch['structureRecords'] for batch in result['deliveries']))
        queued = self.hub.replicas['workstation']['queue']
        self.assertEqual(queued[-1]['structureRecords'], [{'id': 'f', 'value': 'peer'}])

    async def test_baseline_commit_failure_retains_intent(self):
        self.hub.save_linux_active_baseline.return_value = False
        self.assertFalse((await self.exchange('polaris', 'one'))['ok'])
        self.assertTrue(self.hub.intent_file.exists())
        self.assertIsNone(self.hub.replicas['polaris']['last'])


    async def test_reenroll_requires_exact_alignment_and_archives_prior_queue(self):
        prior = copy.deepcopy(self.hub.replicas['workstation'])
        self.hub.replicas['workstation']['queue'].append({'closedTabIds': ['old']})
        wrong = await self.call('workstation', 'participant-reenroll', tabIds=['different'], records={'f': ['folder', 'd']})
        self.assertFalse(wrong['ok'])
        self.assertTrue(self.hub.replicas['workstation']['queue'])
        right = await self.call('workstation', 'participant-reenroll', tabIds=['t'], records={'f': ['folder', 'd']})
        self.assertTrue(right['ok'])
        archives = list(self.hub.replica_file.parent.glob('workstation-before-reenroll-*.json'))
        self.assertEqual(len(archives), 1)
        self.assertEqual(json.loads(archives[0].read_text())['queue'], [{'closedTabIds': ['old']}])
        self.assertEqual(self.hub.replicas['workstation']['queue'], [])



    async def test_reenroll_persistence_failure_keeps_old_peer_in_memory(self):
        self.hub.replicas['workstation']['queue'].append({'closedTabIds': ['old']})
        before = copy.deepcopy(self.hub.replicas['workstation'])
        with patch.object(self.hub, 'persist_replicas', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                await self.call('workstation', 'participant-reenroll', tabIds=['t'], records={'f': ['folder', 'd']})
        self.assertEqual(self.hub.replicas['workstation'], before)



    async def test_noop_does_not_apply_or_queue_empty_batches(self):
        self.local_delta.fingerprint = 'steady'
        result = await self.exchange('polaris', 'quiet')
        self.assertTrue(result['ok'])
        self.assertEqual(result['deliveries'], [])
        self.hub.apply_mac_changes.assert_not_awaited()
        self.assertEqual(self.hub.replicas['workstation']['queue'], [])
        self.assertEqual(self.hub.save_linux_active_baseline.call_args.args[2], 'steady')



class ParticipantAgent(unittest.TestCase):
    def setUp(self):
        import mac_agent as m
        self.m = m
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        baseline = self.root / 'active-baseline.json'
        baseline.write_text(json.dumps({'identity': 'old', 'tabIds': ['t'], 'records': {'f': ['folder', 'd']}}))
        def snapshot_changes(baseline, *, same_browser, skip_ids):
            return [], [], {'f': ['folder', 'd']}
        replacements = dict(BASE=self.root, ACTIVE_BASELINE=baseline,
                            ensure_control=lambda: True, release_control=lambda: True,
                            twilight_identity=lambda: 'new', twilight_profile=lambda: self.root,
                            live_tab_ids=lambda: {'added'}, export_tab_records=lambda ids: [{'id': x} for x in ids],
                            structure_changes=snapshot_changes)
        for name, value in replacements.items():
            item = patch.object(m, name, value)
            item.start()
            self.addCleanup(item.stop)
        item = patch.object(m.cfg, 'PARTICIPANT_ID', 'workstation')
        item.start()
        self.addCleanup(item.stop)

    def test_offline_preserves_exact_request_and_identity_suppresses_close(self):
        with patch.object(self.m, 'participant_rpc', return_value=None):
            self.assertFalse(self.m.participant_cycle())
        pending = json.loads((self.root / 'participant-pending.json').read_text())
        self.assertEqual(pending['message']['closedTabIds'], [])
        self.assertFalse(pending['message']['sameBrowser'])
        with patch.object(self.m, 'participant_rpc', return_value=None) as rpc:
            self.assertFalse(self.m.participant_cycle())
            self.assertEqual(rpc.call_args.args[0], pending['message'])

    def test_failed_apply_never_saves_baseline_or_sends_ack(self):
        def reply(message):
            return {'ok': True, 'requestId': message['requestId'], 'deliveries': [{'closedTabIds': ['added']}]}
        with patch.object(self.m, 'participant_rpc', side_effect=reply) as rpc, \
             patch.object(self.m, 'apply_changes', return_value=None), \
             patch.object(self.m, 'save_active_baseline') as save:
            self.assertFalse(self.m.participant_cycle())
            save.assert_not_called()
            self.assertEqual(rpc.call_count, 1)
        self.assertTrue((self.root / 'participant-receive-intent.json').exists())
        with self.assertRaises(RuntimeError):
            self.m.participant_cycle()

    def test_lost_ack_retries_ack_without_reapplying(self):
        def reply(message):
            if message['event'] == 'participant-ack':
                return None
            return {'ok': True, 'requestId': message['requestId'], 'deliveries': []}
        with patch.object(self.m, 'participant_rpc', side_effect=reply), \
             patch.object(self.m, 'save_active_baseline', return_value=True):
            self.assertFalse(self.m.participant_cycle())
        with patch.object(self.m, 'participant_rpc', return_value={'ok': True}) as rpc, \
             patch.object(self.m, 'apply_changes') as apply:
            self.assertTrue(self.m.participant_cycle())
            self.assertEqual(rpc.call_args.args[0]['event'], 'participant-ack')
            apply.assert_not_called()
        self.assertFalse((self.root / 'participant-pending.json').exists())

    def test_initialize_refuses_existing_baseline_without_browser_access(self):
        with patch.object(self.m.sys, 'argv', ['mac_agent.py', 'initialize', '/unused']), \
             patch.object(self.m, 'ensure_control') as control:
            with self.assertRaisesRegex(ValueError, 'existing baseline'):
                self.m.participant_initialize()
            control.assert_not_called()

    def test_pending_restart_blocks_before_rpc_or_apply(self):
        with patch.object(self.m, 'participant_rpc', return_value=None):
            self.assertFalse(self.m.participant_cycle())
        with patch.object(self.m, 'twilight_identity', return_value='restarted'), \
             patch.object(self.m, 'participant_rpc') as rpc, \
             patch.object(self.m, 'apply_changes') as apply:
            self.assertFalse(self.m.participant_cycle())
            rpc.assert_not_called()
            apply.assert_not_called()

    def test_offline_later_edit_is_retained_for_next_export(self):
        with patch.object(self.m, 'participant_rpc', return_value=None):
            self.assertFalse(self.m.participant_cycle())
        current = {'f': ['folder', 'later-local']}
        def reply(message):
            if message['event'] == 'participant-ack':
                return {'ok': True}
            return {'ok': True, 'requestId': message['requestId'], 'deliveries': [
                {'structureRecords': [{'id': 'f', 'value': 'older-remote'}]}]}
        report = {'ok': True, 'before': current, 'records': current}
        with patch.object(self.m, 'participant_rpc', side_effect=reply), \
             patch.object(self.m, 'structure_changes', return_value=([], [], current)), \
             patch.object(self.m, 'apply_changes', return_value=report) as apply, \
             patch.object(self.m, 'save_active_baseline', return_value=True) as save:
            self.assertTrue(self.m.participant_cycle())
            self.assertEqual(apply.call_args.args[2], [])
            self.assertEqual(save.call_args.kwargs['records']['f'], ['folder', 'd'])

    def test_later_edit_survives_remote_deletion_and_is_recreated_next_cycle(self):
        with patch.object(self.m, 'participant_rpc', return_value=None):
            self.assertFalse(self.m.participant_cycle())
        current = {'f': ['folder', 'later-local']}
        def reply(message):
            if message['event'] == 'participant-ack':
                return {'ok': True}
            return {'ok': True, 'requestId': message['requestId'], 'deliveries': [
                {'deletedStructureIds': ['f']}]}
        report = {'ok': True, 'before': current, 'records': current}
        with patch.object(self.m, 'participant_rpc', side_effect=reply), \
             patch.object(self.m, 'structure_changes', return_value=([], [], current)), \
             patch.object(self.m, 'apply_changes', return_value=report) as apply, \
             patch.object(self.m, 'save_active_baseline', return_value=True) as save:
            self.assertTrue(self.m.participant_cycle())
            self.assertEqual(apply.call_args.args[3], [])
            self.assertNotIn('f', save.call_args.kwargs['records'])

    def test_rpc_timeout_is_transient_and_preserves_pending(self):
        import subprocess
        with patch.object(self.m, 'run', side_effect=subprocess.TimeoutExpired(['ssh'], 120)):
            self.assertFalse(self.m.participant_cycle())
        self.assertTrue((self.root / 'participant-pending.json').is_file())
        self.assertFalse((self.root / 'participant-receive-intent.json').exists())

    def test_reenroll_refuses_stale_identity_ids_or_digests_without_rpc(self):
        baseline_file = self.root / 'active-baseline.json'
        for baseline in (
            {'identity': 'old', 'tabIds': ['added'], 'records': {'f': ['folder', 'd']}},
            {'identity': 'new', 'tabIds': ['t'], 'records': {'f': ['folder', 'd']}},
            {'identity': 'new', 'tabIds': ['added'], 'records': {'f': ['folder', 'old']}},
        ):
            baseline_file.write_text(json.dumps(baseline))
            with patch.object(self.m, 'participant_rpc') as rpc:
                self.assertFalse(self.m.participant_cycle(enroll=True, replacing=True))
                rpc.assert_not_called()
        baseline_file.write_text(json.dumps({'identity': 'new', 'tabIds': ['added'], 'records': {'f': ['folder', 'd']}}))
        with patch.object(self.m, 'participant_rpc', return_value={'ok': True}) as rpc:
            self.assertTrue(self.m.participant_cycle(enroll=True, replacing=True))
            self.assertEqual(rpc.call_args.args[0]['event'], 'participant-reenroll')

    def test_reenroll_refuses_pending_transfer_without_exchange(self):
        (self.root / 'participant-pending.json').write_text('{}')
        with patch.object(self.m, 'participant_rpc') as rpc:
            self.assertFalse(self.m.participant_cycle(enroll=True, replacing=True))
            rpc.assert_not_called()

    def test_quiet_poll_never_acquires_browser_control(self):
        (self.root / 'active-baseline.json').write_text(json.dumps({
            'identity': 'new', 'tabIds': ['added'], 'records': {'f': ['folder', 'd']}, 'fingerprint': 'steady'}))
        def reply(message):
            if message['event'] == 'participant-ack':
                return {'ok': True}
            return {'ok': True, 'requestId': message['requestId'], 'deliveries': []}
        with patch.object(self.m, 'fingerprint', return_value='steady'), \
             patch.object(self.m, 'tab_ids', return_value={'added'}), \
             patch.object(self.m, 'participant_rpc', side_effect=reply), \
             patch.object(self.m, 'ensure_control') as acquire, \
             patch.object(self.m, 'structure_changes') as collect, \
             patch.object(self.m, 'apply_changes') as apply, \
             patch.object(self.m, 'save_active_baseline', return_value=True) as save:
            self.assertTrue(self.m.participant_cycle())
            acquire.assert_not_called()
            collect.assert_not_called()
            apply.assert_not_called()
            self.assertEqual(save.call_args.kwargs['stored_fingerprint'], 'steady')

    def test_file_save_during_collection_is_not_cached_as_acknowledged(self):
        def reply(message):
            if message['event'] == 'participant-ack':
                return {'ok': True}
            return {'ok': True, 'requestId': message['requestId'], 'deliveries': []}
        with patch.object(self.m, 'fingerprint', side_effect=['before', 'newer-save']), \
             patch.object(self.m, 'participant_rpc', side_effect=reply), \
             patch.object(self.m, 'save_active_baseline', return_value=True) as save:
            self.assertTrue(self.m.participant_cycle())
            self.assertIsNone(save.call_args.kwargs['stored_fingerprint'])


class RelayCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for patcher in (patch.object(c, 'STATE_DIR', self.root),
                        patch.object(c.cfg, 'PARTICIPANTS', ('polaris', 'sirius', 'sirius-b'))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.snapshot = self.root / 'snapshot.json'
        self.snapshot.write_text(json.dumps({'tabIds': ['t'], 'records': {'f': ['folder', 'd']}}))
        self.relay = c.RelayCoordinator()
        self.relay.init_relay_baseline(self.snapshot)
        for name in ('polaris', 'sirius-b'):
            result = await self.call(name, 'participant-enroll', tabIds=['t'], records={'f': ['folder', 'd']})
            self.assertTrue(result['ok'])

    async def call(self, name, event='participant-exchange', **fields):
        return await self.relay.participant_event(dict(protocol=2, participantId=name, event=event, **fields))

    async def exchange(self, name, request, **fields):
        return await self.call(name, requestId=request, sameBrowser=True, **fields)

    async def ack(self, name, request, records=None):
        peer = self.relay.replicas[name]
        return await self.call(name, 'participant-ack', requestId=request,
                               tabIds=peer['tabIds'],
                               baselineRecords=peer['records'] if records is None else records)

    async def test_init_refuses_existing_baseline_or_replicas(self):
        with self.assertRaisesRegex(ValueError, 'existing relay baseline'):
            self.relay.init_relay_baseline(self.snapshot)

    async def test_relay_bidirectional_fanout_and_baseline_advancement(self):
        r1 = await self.exchange('polaris', 'req-1', openedTabRecords=[{'id': 'from-mac'}])
        self.assertTrue(r1['ok'])
        self.assertEqual(r1['deliveries'], [])
        # While polaris exchange is unacked, a third peer cannot enroll mid-flight.
        blocked = await self.call('sirius', 'participant-enroll', tabIds=['t'], records={'f': ['folder', 'd']})
        self.assertFalse(blocked['ok'])
        new_records = {'f': ['folder', 'd'], 'from-mac': ['tab', 'd1']}
        self.assertTrue((await self.ack('polaris', 'req-1', records=new_records))['ok'])
        # Polaris queue is empty so relay baseline advances to the acknowledged state.
        self.assertEqual(self.relay.read_relay_baseline(), {
            'tabIds': ['from-mac', 't'],
            'records': new_records,
        })
        # sirius-b pulls the delivery and pushes its own tab.
        r2 = await self.exchange('sirius-b', 'req-2', openedTabRecords=[{'id': 'from-win'}])
        self.assertTrue(r2['ok'])
        self.assertEqual(r2['deliveries'][0]['openedTabRecords'], [{'id': 'from-mac'}])
        merged_records = {'f': ['folder', 'd'], 'from-mac': ['tab', 'd1'], 'from-win': ['tab', 'd2']}
        self.assertTrue((await self.ack('sirius-b', 'req-2', records=merged_records))['ok'])
        self.assertEqual(self.relay.read_relay_baseline(), {
            'tabIds': ['from-mac', 'from-win', 't'],
            'records': merged_records,
        })
        # Restart persistence preserves both replicas and canonical baseline.
        restarted = c.RelayCoordinator()
        self.assertEqual(restarted.replicas, self.relay.replicas)
        self.assertEqual(restarted.read_relay_baseline(), self.relay.read_relay_baseline())

    async def test_stale_ack_with_pending_queue_does_not_regress_relay_baseline(self):
        # polaris opens p1 (does not ACK yet); sirius-b opens w1 and ACKs.
        self.assertTrue((await self.exchange('polaris', 'p1', openedTabRecords=[{'id': 'p1'}]))['ok'])
        self.assertTrue((await self.exchange('sirius-b', 'w1', openedTabRecords=[{'id': 'w1'}]))['ok'])
        after_w1 = {'f': ['folder', 'd'], 'p1': ['tab', 'dp'], 'w1': ['tab', 'dw']}
        self.assertTrue((await self.ack('sirius-b', 'w1', records=after_w1))['ok'])
        self.assertEqual(self.relay.read_relay_baseline()['tabIds'], ['p1', 't', 'w1'])
        # Now polaris ACKs its older p1 exchange; polaris still has w1 in its queue,
        # so relay baseline must NOT regress to ['p1', 't'].
        self.assertTrue((await self.ack('polaris', 'p1', records={'f': ['folder', 'd'], 'p1': ['tab', 'dp']}))['ok'])
        self.assertEqual(self.relay.read_relay_baseline()['tabIds'], ['p1', 't', 'w1'])

    async def test_relay_conflict_later_edit_wins_and_reenroll_archives(self):
        self.assertTrue((await self.exchange('polaris', 'p1', structureRecords=[{'id': 'f', 'value': 'mac'}]))['ok'])
        self.assertTrue((await self.ack('polaris', 'p1', records={'f': ['folder', 'dm']}))['ok'])
        r2 = await self.exchange('sirius-b', 'w1', structureRecords=[{'id': 'f', 'value': 'win'}])
        self.assertEqual(r2['deliveries'][0]['structureRecords'], [])
        self.assertEqual(self.relay.replicas['polaris']['queue'][-1]['structureRecords'], [{'id': 'f', 'value': 'win'}])
        self.assertTrue((await self.ack('sirius-b', 'w1', records={'f': ['folder', 'dw']}))['ok'])
        self.assertTrue((await self.call('polaris', 'participant-reenroll', tabIds=['t'], records={'f': ['folder', 'dw']}))['ok'])
        self.assertEqual(len(list(self.root.glob('polaris-before-reenroll-*.json'))), 1)
        self.assertEqual(self.relay.replicas['polaris']['queue'], [])

    async def test_relay_duplicate_ack_is_idempotent_and_does_not_overwrite_baseline(self):
        self.assertTrue((await self.exchange('polaris', 'p1', openedTabRecords=[{'id': 'p1'}]))['ok'])
        first_records = {'f': ['folder', 'd1'], 'p1': ['tab', 'dp1']}
        self.assertTrue((await self.ack('polaris', 'p1', records=first_records))['ok'])
        # Duplicate ACK with drifted records must be a no-op and preserve canonical baseline.
        drifted = {'f': ['folder', 'drifted'], 'p1': ['tab', 'drifted']}
        self.assertTrue((await self.ack('polaris', 'p1', records=drifted))['ok'])
        self.assertEqual(self.relay.replicas['polaris']['records'], first_records)
        self.assertEqual(self.relay.read_relay_baseline()['records'], first_records)

    async def test_relay_status_is_read_only(self):
        persisted = (self.root / 'participants.json').read_text()
        status = await self.call('polaris', 'participant-status')
        self.assertEqual(status, {'ok': True, 'last': None, 'awaitingAck': False,
                                  'tabIds': ['t'], 'records': {'f': ['folder', 'd']}})
        self.assertEqual((self.root / 'participants.json').read_text(), persisted)
        self.assertFalse((await self.call('sirius', 'participant-status'))['ok'])
        self.assertTrue((await self.exchange('polaris', 'p1'))['ok'])
        self.assertEqual((await self.call('polaris', 'participant-status'))['awaitingAck'], True)
        self.assertTrue((await self.ack('polaris', 'p1'))['ok'])
        status = await self.call('polaris', 'participant-status')
        self.assertEqual((status['last'], status['awaitingAck']), ('p1', False))

    async def test_relay_without_multiparticipant_is_rejected(self):
        with patch.object(c.cfg, 'RELAY', True), \
             patch.object(c.cfg, 'MULTIPARTICIPANT', False), \
             patch.object(c.cfg, 'prepare_directories'):
            with self.assertRaisesRegex(ValueError, 'multiparticipant'):
                await c.main()


class PendingAcrossBrowserRestart(unittest.TestCase):
    """A participant whose browser restarted with an exchange still pending, against a real relay."""

    def setUp(self):
        import mac_agent as m
        self.m = m
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        relay_state = self.root / 'relay'
        relay_state.mkdir()
        self.baseline = self.root / 'active-baseline.json'
        self.pending = self.root / 'participant-pending.json'
        self.identity = 'browser-before'
        self.live = {'t'}
        self.fingerprint = 'steady'
        self.transport = 'online'
        self.sent = []
        for item in (patch.object(c, 'STATE_DIR', relay_state),
                     patch.object(c.cfg, 'PARTICIPANTS', ('workstation',)),
                     patch.object(c.cfg, 'PARTICIPANT_ID', 'workstation')):
            item.start()
            self.addCleanup(item.stop)
        snapshot = self.root / 'snapshot.json'
        snapshot.write_text(json.dumps({'tabIds': ['t'], 'records': {'f': ['folder', 'd']}}))
        self.relay = c.RelayCoordinator()
        self.relay.init_relay_baseline(snapshot)
        self.assertTrue(self.deliver({'protocol': 2, 'participantId': 'workstation', 'event': 'participant-enroll',
                                      'tabIds': ['t'], 'records': {'f': ['folder', 'd']}})['ok'])
        self.baseline.write_text(json.dumps({'identity': 'browser-before', 'tabIds': ['t'],
                                             'records': {'f': ['folder', 'd']}, 'fingerprint': 'steady'}))
        def changes(baseline, *, same_browser, skip_ids):
            return [], [], {'f': ['folder', 'd']}
        replacements = dict(BASE=self.root, ACTIVE_BASELINE=self.baseline,
                            ensure_control=lambda: True, release_control=lambda: True,
                            twilight_identity=lambda: self.identity, twilight_profile=lambda: self.root,
                            fingerprint=lambda profile: self.fingerprint, tab_ids=lambda profile: set(self.live),
                            structure_hash=lambda profile: 'hash', live_tab_ids=lambda: set(self.live),
                            export_tab_records=lambda ids: [{'id': x} for x in sorted(ids)],
                            structure_changes=changes, participant_rpc=self.rpc)
        for name, value in replacements.items():
            item = patch.object(m, name, value)
            item.start()
            self.addCleanup(item.stop)

    def deliver(self, message):
        return asyncio.run(self.relay.participant_event(copy.deepcopy(message)))

    def rpc(self, message):
        self.sent.append(message)
        if self.transport == 'request-lost':
            return None
        response = self.deliver(message)
        return None if self.transport == 'reply-lost' else response

    def pending_before_restart(self):
        self.assertTrue(self.m.participant_cycle())
        self.transport = 'request-lost'
        self.assertFalse(self.m.participant_cycle())
        self.transport = 'online'
        self.identity = 'browser-after-restart'
        self.sent.clear()
        return json.loads(self.pending.read_text())

    def assert_stays_blocked(self, pending):
        replicas = copy.deepcopy(self.relay.replicas)
        for _ in range(2):
            self.assertFalse(self.m.participant_cycle())
        self.assertEqual(json.loads(self.pending.read_text()), pending)
        self.assertEqual(self.relay.replicas, replicas)
        self.assertNotIn('participant-exchange', [message['event'] for message in self.sent])

    def test_empty_exchange_the_relay_never_committed_is_rebuilt_under_the_new_browser(self):
        pending = self.pending_before_restart()
        self.assertTrue(self.m.participant_cycle())
        self.assertFalse(self.pending.exists())
        exchange = [message for message in self.sent if message['event'] == 'participant-exchange']
        self.assertEqual(len(exchange), 1)
        self.assertNotEqual(exchange[0]['requestId'], pending['message']['requestId'])
        self.assertFalse(exchange[0]['sameBrowser'])
        self.assertEqual(exchange[0]['closedTabIds'], [])
        self.assertEqual(json.loads(self.baseline.read_text())['identity'], 'browser-after-restart')
        peer = self.relay.replicas['workstation']
        self.assertEqual((peer['last'], peer['acked'], peer['tabIds']), (exchange[0]['requestId'], True, ['t']))
        self.assertTrue(self.m.participant_cycle())

    def test_exchange_the_relay_committed_but_whose_reply_was_lost_stays_pending(self):
        self.assertTrue(self.m.participant_cycle())
        self.transport = 'reply-lost'
        self.assertFalse(self.m.participant_cycle())
        pending = json.loads(self.pending.read_text())
        self.assertEqual(self.relay.replicas['workstation']['last'], pending['message']['requestId'])
        self.transport = 'online'
        self.identity = 'browser-after-restart'
        self.sent.clear()
        self.assert_stays_blocked(pending)

    def test_pending_exchange_carrying_a_change_is_kept_without_asking_the_relay(self):
        self.assertTrue(self.m.participant_cycle())
        self.transport = 'request-lost'
        self.live = {'t', 'opened-offline'}
        self.fingerprint = 'edited'
        self.assertFalse(self.m.participant_cycle())
        pending = json.loads(self.pending.read_text())
        self.assertEqual(pending['message']['openedTabRecords'], [{'id': 'opened-offline'}])
        self.transport = 'online'
        self.identity = 'browser-after-restart'
        self.sent.clear()
        self.assert_stays_blocked(pending)
        self.assertEqual(self.sent, [])

    def test_pending_change_matching_the_baseline_inventory_is_still_kept(self):
        pending = self.pending_before_restart()
        pending['message']['structureRecords'] = [{'id': 'f', 'value': 'edited-offline'}]
        self.pending.write_text(json.dumps(pending))
        self.assert_stays_blocked(pending)
        self.assertEqual(self.sent, [])

    def test_same_browser_retries_the_exact_request_without_asking_status(self):
        pending = self.pending_before_restart()
        self.identity = 'browser-before'
        self.assertTrue(self.m.participant_cycle())
        self.assertEqual([message['event'] for message in self.sent], ['participant-exchange', 'participant-ack'])
        self.assertEqual(self.sent[0], pending['message'])

    def test_relay_holding_another_inventory_keeps_the_exchange_pending(self):
        pending = self.pending_before_restart()
        self.relay.replicas['workstation']['records'] = {'f': ['folder', 'other']}
        self.assert_stays_blocked(pending)

    def test_local_baseline_differing_from_the_pending_exchange_keeps_it(self):
        pending = self.pending_before_restart()
        baseline = json.loads(self.baseline.read_text())
        baseline['tabIds'] = ['t', 'u']
        self.baseline.write_text(json.dumps(baseline))
        self.assert_stays_blocked(pending)
        self.assertEqual(self.sent, [])

    def test_relay_without_the_status_query_keeps_the_exchange_pending(self):
        pending = self.pending_before_restart()
        def old_relay(message):
            self.sent.append(message)
            if message['event'] == 'participant-status':
                return {'ok': False, 'error': 'invalid exchange'}
            return self.deliver(message)
        with patch.object(self.m, 'participant_rpc', old_relay):
            self.assert_stays_blocked(pending)

    def test_unreachable_relay_keeps_the_exchange_pending(self):
        pending = self.pending_before_restart()
        self.transport = 'request-lost'
        self.assert_stays_blocked(pending)

    def test_pending_acknowledgement_is_never_dropped(self):
        self.assertTrue(self.m.participant_cycle())
        def ack_lost(message):
            self.sent.append(message)
            return None if message['event'] == 'participant-ack' else self.deliver(message)
        with patch.object(self.m, 'participant_rpc', ack_lost):
            self.assertFalse(self.m.participant_cycle())
        pending = json.loads(self.pending.read_text())
        self.assertIn('ack', pending)
        self.identity = 'browser-after-restart'
        self.sent.clear()
        self.assert_stays_blocked(pending)
        self.assertEqual(self.sent, [])


class WindowsWslControlTests(unittest.TestCase):
    def test_wsl_windows_path_translation(self):
        self.assertEqual(
            bfs_config.wsl_to_windows_path(Path('/mnt/c/Users/user/AppData/Local/twilight-focus-sync/windows-control-request')),
            r'C:\Users\user\AppData\Local\twilight-focus-sync\windows-control-request',
        )
        self.assertEqual(
            bfs_config.windows_to_wsl_path(r'C:\Users\user\AppData\Roaming\zen\Profiles\abc'),
            Path('/mnt/c/Users/user/AppData/Roaming/zen/Profiles/abc'),
        )
        with self.assertRaises(ValueError):
            bfs_config.wsl_to_windows_path(Path('/home/user/.local/share/twilight-focus-sync'))

    def test_prepare_directories_rejects_non_private_directory_after_chmod(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / 'data'
            state = Path(tmp) / 'state'
            fake_stat = os.stat_result((0o40777, 0, 0, 1, os.getuid(), os.getgid(), 0, 0, 0, 0))
            with patch.object(bfs_config, 'DATA_DIR', data), \
                 patch.object(bfs_config, 'STATE_DIR', state), \
                 patch.object(Path, 'stat', return_value=fake_stat):
                with self.assertRaisesRegex(ValueError, 'not private after chmod 0700'):
                    bfs_config.prepare_directories()

    def test_install_bridge_returns_false_on_non_windows_path(self):
        import windows_control
        with patch.object(windows_control, 'twilight_identity', return_value='10:20'), \
             patch.object(windows_control, 'marionette_ready', return_value=True), \
             patch.object(windows_control, 'CONTROL_REQUEST', Path('/home/user/req')), \
             patch.object(windows_control, 'BRIDGE_STATUS', Path('/home/user/status')):
            self.assertFalse(windows_control.install_bridge())

    def test_windows_identity_filters_contentproc_and_picks_newest(self):
        import bridge_client
        import subprocess
        sample = json.dumps([
            {'pid': 100, 'exe': r'C:\Program Files\Zen Twilight\zen.exe', 'cmd': '"C:\\Program Files\\Zen Twilight\\zen.exe" -contentproc', 'started': 3000},
            {'pid': 101, 'exe': r'C:\Program Files\Zen Twilight\zen.exe', 'cmd': '"C:\\Program Files\\Zen Twilight\\zen.exe"', 'started': 1000},
            {'pid': 102, 'exe': r'c:\program files\zen twilight\zen.exe', 'cmd': '"C:\\Program Files\\Zen Twilight\\zen.exe"', 'started': 2000},
        ])
        completed = subprocess.CompletedProcess(['powershell.exe'], 0, stdout=sample, stderr='')
        with patch('bridge_client.subprocess.run', return_value=completed):
            self.assertEqual(
                bridge_client.browser_identity(r'C:\Program Files\Zen Twilight\zen.exe', system='Windows'),
                '102:2000',
            )
            self.assertTrue(bridge_client.identity_is_current('102:2000', r'C:\Program Files\Zen Twilight\zen.exe', system='Windows'))
            self.assertFalse(bridge_client.identity_is_current('100:3000', r'C:\Program Files\Zen Twilight\zen.exe', system='Windows'))

    def test_windows_profile_filter(self):
        import windows_control
        configured = Path('/mnt/c/Users/user/AppData/Roaming/zen/Profiles/abc.Default (twilight)')
        self.assertFalse(windows_control._command_runs_other_profile(r'"C:\Program Files\Zen Twilight\zen.exe"', configured))
        self.assertFalse(windows_control._command_runs_other_profile(
            r'"C:\Program Files\Zen Twilight\zen.exe" --profile "c:\users\user\appdata\roaming\zen\profiles\abc.default (twilight)"',
            configured,
        ))
        self.assertTrue(windows_control._command_runs_other_profile(
            r'"C:\Program Files\Zen Twilight\zen.exe" --profile "C:\Temp\other-profile"',
            configured,
        ))


class OfflineQueueBatchingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.hub_state = self.root / 'hub'
        self.relay_state = self.root / 'relay'
        self.hub_state.mkdir()
        self.relay_state.mkdir()

    def _make_hub(self):
        hub = c.ParticipantCoordinator()
        hub.read_linux_baseline = lambda: {'tabIds': ['t'], 'records': {'f': ['folder', 'd']}}
        hub.linux_twilight_identity = lambda: 'hub-process'
        local_delta = c.Outgoing()
        local_delta.tab_ids = {'t'}
        local_delta.records = {'f': ['folder', 'd']}
        hub.linux_outgoing = AsyncMock(return_value=local_delta)
        hub.apply_mac_changes = AsyncMock(return_value={'ok': True})
        hub.save_linux_active_baseline = AsyncMock(return_value=True)
        return hub

    def _make_relay(self):
        snapshot = self.root / 'relay-snapshot.json'
        snapshot.write_text(json.dumps({'tabIds': ['t'], 'records': {'f': ['folder', 'd']}}))
        relay = c.RelayCoordinator()
        relay.init_relay_baseline(snapshot)
        return relay

    async def _run_batch_drain_scenario(self, mode: str):
        state_dir = self.hub_state if mode == 'hub' else self.relay_state
        with patch.object(c, 'STATE_DIR', state_dir), \
                patch.object(c, 'STATE_FILE', state_dir / 'state.json'), \
                patch.object(c.cfg, 'PARTICIPANTS', ('polaris', 'sirius', 'workstation')), \
                patch.object(c.cfg, 'COORDINATOR_ID', 'sirius'):
            coord = self._make_hub() if mode == 'hub' else self._make_relay()
            for name in ('polaris', 'workstation'):
                res = await coord.participant_event({
                    'protocol': 2, 'participantId': name, 'event': 'participant-enroll',
                    'tabIds': ['t'], 'records': {'f': ['folder', 'd']},
                })
                self.assertTrue(res['ok'])

            # Workstation queues 5 batches while polaris is offline (~600 bytes each).
            for i in range(5):
                rec = {'id': f'w{i}', 'payload': 'x' * 450}
                ex = await coord.participant_event({
                    'protocol': 2, 'participantId': 'workstation', 'event': 'participant-exchange',
                    'requestId': f'ws-{i}', 'sameBrowser': True, 'openedTabRecords': [rec],
                })
                self.assertTrue(ex['ok'])
                peer_ws = coord.replicas['workstation']
                ack = await coord.participant_event({
                    'protocol': 2, 'participantId': 'workstation', 'event': 'participant-ack',
                    'requestId': f'ws-{i}', 'tabIds': peer_ws['tabIds'], 'baselineRecords': peer_ws['records'],
                })
                self.assertTrue(ack['ok'])

            budget = 1400  # fits at most 2 deliveries per reply, forcing 3 batches
            with patch.object(c.cfg, 'MAX_MESSAGE_BYTES', budget):
                req1 = {
                    'protocol': 2, 'participantId': 'polaris', 'event': 'participant-exchange',
                    'requestId': 'p-1', 'sameBrowser': True, 'openedTabRecords': [{'id': 'p0'}],
                }
                reply1 = await coord.participant_event(req1)
                self.assertTrue(reply1['ok'], reply1)
                self.assertLessEqual(c.wire_json_size(reply1), budget)
                self.assertEqual(reply1['count'], len(reply1['deliveries']))
                self.assertGreater(reply1['count'], 0)
                self.assertLess(reply1['count'], 5)
                self.assertTrue(reply1['hasMore'])

                # Idempotent retry of p-1 before ACK (even after a concurrent fanout + restart).
                ws_mid = await coord.participant_event({
                    'protocol': 2, 'participantId': 'workstation', 'event': 'participant-exchange',
                    'requestId': 'ws-mid', 'sameBrowser': True, 'openedTabRecords': [{'id': 'w-mid', 'payload': 'm' * 450}],
                })
                self.assertTrue(ws_mid['ok'])
                restarted = self._make_hub() if mode == 'hub' else c.RelayCoordinator()
                replay1 = await restarted.participant_event(req1)
                self.assertEqual(replay1, reply1)
                if mode == 'hub':
                    self.assertEqual(coord.apply_mac_changes.await_count, 7)  # 5 ws + p-1 + ws-mid
                    restarted.apply_mac_changes.assert_not_awaited()

                # ACK batch 1 (and duplicate ACK) removes only batch 1's prefix.
                peer_p = restarted.replicas['polaris']
                received_ids = [d['openedTabRecords'][0]['id'] for d in reply1['deliveries']]
                self.assertEqual(set(peer_p['tabIds']), {'t', 'p0', *received_ids})
                ack1 = {
                    'protocol': 2, 'participantId': 'polaris', 'event': 'participant-ack',
                    'requestId': 'p-1', 'tabIds': peer_p['tabIds'], 'baselineRecords': peer_p['records'],
                }
                self.assertTrue((await restarted.participant_event(ack1))['ok'])
                queue_after_ack1 = copy.deepcopy(restarted.replicas['polaris']['queue'])
                self.assertTrue((await restarted.participant_event(ack1))['ok'])
                self.assertEqual(restarted.replicas['polaris']['queue'], queue_after_ack1)
                self.assertGreater(len(queue_after_ack1), 0)

                # Drain remaining batches until converged.
                step = 2
                while True:
                    req = {
                        'protocol': 2, 'participantId': 'polaris', 'event': 'participant-exchange',
                        'requestId': f'p-{step}', 'sameBrowser': True,
                    }
                    rep = await restarted.participant_event(req)
                    self.assertTrue(rep['ok'], rep)
                    self.assertLessEqual(c.wire_json_size(rep), budget)
                    for d in rep['deliveries']:
                        for tab in d['openedTabRecords']:
                            received_ids.append(tab['id'])
                    peer_p = restarted.replicas['polaris']
                    ack = await restarted.participant_event({
                        'protocol': 2, 'participantId': 'polaris', 'event': 'participant-ack',
                        'requestId': f'p-{step}', 'tabIds': peer_p['tabIds'], 'baselineRecords': peer_p['records'],
                    })
                    self.assertTrue(ack['ok'])
                    if not rep['hasMore']:
                        break
                    step += 1

                self.assertEqual(received_ids, ['w0', 'w1', 'w2', 'w3', 'w4', 'w-mid'])
                self.assertEqual(restarted.replicas['polaris']['queue'], [])
                self.assertEqual(
                    set(restarted.replicas['polaris']['tabIds']),
                    {'t', 'p0', 'w0', 'w1', 'w2', 'w3', 'w4', 'w-mid'},
                )

    async def test_hub_drains_backlog_in_idempotent_batches(self):
        await self._run_batch_drain_scenario('hub')

    async def test_relay_drains_backlog_in_idempotent_batches(self):
        await self._run_batch_drain_scenario('relay')

    async def test_conflict_won_in_batch_one_is_not_replayed_in_batch_two(self):
        with patch.object(c, 'STATE_DIR', self.relay_state), \
                patch.object(c.cfg, 'PARTICIPANTS', ('polaris', 'workstation')):
            relay = self._make_relay()
            for name in ('polaris', 'workstation'):
                self.assertTrue((await relay.participant_event({
                    'protocol': 2, 'participantId': name, 'event': 'participant-enroll',
                    'tabIds': ['t'], 'records': {'f': ['folder', 'd']},
                }))['ok'])
            # Batch 1 in queue: big tab; Batch 2 in queue: older edit to folder f + big tab.
            relay.replicas['polaris']['queue'] = [
                {'closedTabIds': [], 'openedTabRecords': [{'id': 'w1', 'pad': 'a' * 500}],
                 'structureRecords': [], 'deletedStructureIds': []},
                {'closedTabIds': [], 'openedTabRecords': [{'id': 'w2', 'pad': 'b' * 500}],
                 'structureRecords': [{'id': 'f', 'value': 'older-remote'}], 'deletedStructureIds': []},
            ]
            with patch.object(c.cfg, 'MAX_MESSAGE_BYTES', 900):
                r1 = await relay.participant_event({
                    'protocol': 2, 'participantId': 'polaris', 'event': 'participant-exchange',
                    'requestId': 'p-1', 'sameBrowser': True,
                    'structureRecords': [{'id': 'f', 'value': 'newer-polaris'}],
                })
                self.assertTrue(r1['ok'], r1)
                self.assertEqual(r1['count'], 1)
                self.assertTrue(r1['hasMore'])
                peer_p = relay.replicas['polaris']
                self.assertTrue((await relay.participant_event({
                    'protocol': 2, 'participantId': 'polaris', 'event': 'participant-ack',
                    'requestId': 'p-1', 'tabIds': peer_p['tabIds'], 'baselineRecords': {'f': ['folder', 'd-new']},
                }))['ok'])
                # Batch 2 arrives with empty outgoing delta: older edit to f MUST be gone.
                r2 = await relay.participant_event({
                    'protocol': 2, 'participantId': 'polaris', 'event': 'participant-exchange',
                    'requestId': 'p-2', 'sameBrowser': True,
                })
                self.assertTrue(r2['ok'], r2)
                self.assertEqual(r2['deliveries'][0]['openedTabRecords'][0]['id'], 'w2')
                self.assertEqual(r2['deliveries'][0]['structureRecords'], [])
                self.assertFalse(r2['hasMore'])

    async def test_single_oversized_delivery_blocks_cleanly_without_side_effects(self):
        for mode in ('hub', 'relay'):
            state_dir = self.root / f'oversized-{mode}'
            state_dir.mkdir()
            with patch.object(c, 'STATE_DIR', state_dir), \
                    patch.object(c, 'STATE_FILE', state_dir / 'state.json'), \
                    patch.object(c.cfg, 'PARTICIPANTS', ('polaris', 'sirius', 'workstation')), \
                    patch.object(c.cfg, 'COORDINATOR_ID', 'sirius'):
                coord = self._make_hub() if mode == 'hub' else self._make_relay()
                for name in ('polaris', 'workstation'):
                    self.assertTrue((await coord.participant_event({
                        'protocol': 2, 'participantId': name, 'event': 'participant-enroll',
                        'tabIds': ['t'], 'records': {'f': ['folder', 'd']},
                    }))['ok'])
                giant = {'closedTabIds': [], 'openedTabRecords': [{'id': 'huge', 'pad': 'z' * 2000}],
                         'structureRecords': [], 'deletedStructureIds': []}
                coord.replicas['polaris']['queue'].append(giant)
                before_replicas = copy.deepcopy(coord.replicas)
                with patch.object(c.cfg, 'MAX_MESSAGE_BYTES', 1000):
                    res = await coord.participant_event({
                        'protocol': 2, 'participantId': 'polaris', 'event': 'participant-exchange',
                        'requestId': 'p-1', 'sameBrowser': True, 'openedTabRecords': [{'id': 'p-local'}],
                    })
                self.assertFalse(res['ok'])
                self.assertIn('response limit', res['error'])
                self.assertEqual(coord.replicas, before_replicas)
                self.assertEqual(coord.replicas['workstation']['queue'], [])
                if mode == 'hub':
                    coord.apply_mac_changes.assert_not_awaited()
                    self.assertFalse(coord.intent_file.exists())

    def test_exact_wire_byte_boundary_fits_and_one_byte_less_splits(self):
        q = [
            {'closedTabIds': [], 'openedTabRecords': [{'id': 'a', 'pad': 'x' * 100}],
             'structureRecords': [], 'deletedStructureIds': []},
            {'closedTabIds': [], 'openedTabRecords': [{'id': 'b', 'pad': 'y' * 100}],
             'structureRecords': [], 'deletedStructureIds': []},
        ]
        full = c.plan_delivery_batch(q, set(), 'req-exact', 10_000)
        self.assertIsInstance(full, c.DeliveryBatch)
        exact_bytes = c.wire_json_size(full.reply)
        fit = c.plan_delivery_batch(q, set(), 'req-exact', exact_bytes)
        self.assertIsInstance(fit, c.DeliveryBatch)
        self.assertEqual(fit.reply['count'], 2)
        self.assertFalse(fit.reply['hasMore'])
        self.assertEqual(c.wire_json_size(fit.reply), exact_bytes)

        split = c.plan_delivery_batch(q, set(), 'req-exact', exact_bytes - 1)
        self.assertIsInstance(split, c.DeliveryBatch)
        self.assertEqual(split.reply['count'], 1)
        self.assertTrue(split.reply['hasMore'])
        self.assertLessEqual(c.wire_json_size(split.reply), exact_bytes - 1)

    async def test_real_16_mib_backlog_converges_over_unix_socket_and_focusctl(self):
        import contextlib
        import io
        import focusctl
        state_dir = self.root / 'e2e-16mib'
        state_dir.mkdir()
        sock_path = state_dir / 'coordinator.sock'
        with patch.object(c, 'STATE_DIR', state_dir), \
                patch.object(c.cfg, 'PARTICIPANTS', ('polaris', 'workstation')):
            relay = self._make_relay()
            for name in ('polaris', 'workstation'):
                self.assertTrue((await relay.participant_event({
                    'protocol': 2, 'participantId': name, 'event': 'participant-enroll',
                    'tabIds': ['t'], 'records': {'f': ['folder', 'd']},
                }))['ok'])
            # Reproduces the exact audit scenario: 17 x ~1 MiB queued batches (>17 MiB > 16 MiB).
            blob = 'x' * (1024 * 1024)
            for i in range(17):
                relay.replicas['polaris']['queue'].append({
                    'closedTabIds': [],
                    'openedTabRecords': [{'id': f'big-{i}', 'data': blob}],
                    'structureRecords': [],
                    'deletedStructureIds': [],
                })
            server = await c.start_server(relay, sock_path)

            def call_focusctl(payload_dict: dict) -> tuple[int, dict]:
                buf_out = io.StringIO()
                buf_in = io.StringIO(json.dumps(payload_dict, separators=(',', ':')))
                with patch.object(focusctl.cfg, 'SOCKET', sock_path), \
                        patch('sys.argv', ['focusctl.py', '-']), \
                        patch('sys.stdin', buf_in), \
                        contextlib.redirect_stdout(buf_out):
                    code = focusctl.main()
                return code, json.loads(buf_out.getvalue())

            async with server:
                delivered: list[str] = []
                batches = 0
                while True:
                    batches += 1
                    req = {
                        'protocol': 2, 'participantId': 'polaris', 'event': 'participant-exchange',
                        'requestId': f'big-req-{batches}', 'sameBrowser': True,
                    }
                    code, rep = await asyncio.to_thread(call_focusctl, req)
                    self.assertEqual(code, 0, rep)
                    self.assertTrue(rep['ok'], rep)
                    # Retry same requestId on batch 1 to prove idempotency over the real socket.
                    if batches == 1:
                        code_retry, rep_retry = await asyncio.to_thread(call_focusctl, req)
                        self.assertEqual(code_retry, 0)
                        self.assertEqual(rep_retry, rep)
                    for d in rep['deliveries']:
                        for tab in d['openedTabRecords']:
                            delivered.append(tab['id'])
                    peer_p = relay.replicas['polaris']
                    ack_code, ack_rep = await asyncio.to_thread(call_focusctl, {
                        'protocol': 2, 'participantId': 'polaris', 'event': 'participant-ack',
                        'requestId': f'big-req-{batches}', 'tabIds': peer_p['tabIds'],
                        'baselineRecords': peer_p['records'],
                    })
                    self.assertEqual(ack_code, 0, ack_rep)
                    if not rep['hasMore']:
                        break
            self.assertGreaterEqual(batches, 2)
            self.assertEqual(delivered, [f'big-{i}' for i in range(17)])
            self.assertEqual(relay.replicas['polaris']['queue'], [])
