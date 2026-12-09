import importlib.util
import json
import plistlib
import shutil
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch
import bfs_config as cfg

spec=importlib.util.spec_from_file_location("manage",Path(__file__).resolve().parents[1]/"manage.py")
manage=importlib.util.module_from_spec(spec)
spec.loader.exec_module(manage)


class SetupTests(unittest.TestCase):
    def test_matching_inventory_is_accepted(self):
        own={"tabIds":["a","b"],"spaceIds":["s"],"folderIds":["f"]}
        manage.require_alignment(own,{**own,"tabIds":["b","a"]})

    def test_drift_never_seeds_a_baseline(self):
        own={"tabIds":["a"],"spaceIds":["s"],"folderIds":[]}
        with self.assertRaisesRegex(ValueError,"Sessions differ"):
            manage.require_alignment(own,{**own,"tabIds":["a","extra"]})

    def test_a_service_variable_keeps_its_dollar_and_a_command_path_does_not_expand_one(self):
        home=Path('/home/user')
        _,content=manage.service_files('linux',home/'da$ta',home/'sync.toml',home,environment={'EXTRA':'a$b%c'})
        text=content.decode()
        self.assertIn('Environment="EXTRA=a$b%%c"',text)
        self.assertIn('"/home/user/da$$ta/venv/bin/python"',text)

    def test_mac_plist_uses_chosen_paths(self):
        home=Path('/Users/example user')
        target,content=manage.service_files('mac',home/'Sync & Data',home/'sync.toml',home,environment={'EXTRA':'a<b'})
        data=plistlib.loads(content)
        self.assertEqual(data['ProgramArguments'][3:],[str(home/'Sync & Data/venv/bin/python'),str(home/'Sync & Data/runtime/entry.py')])
        self.assertEqual(data['EnvironmentVariables'],{'BROWSER_FOCUS_SYNC_CONFIG':str(home/'sync.toml'),'EXTRA':'a<b'})
        self.assertIn('LaunchAgents',str(target))

    def test_mac_service_is_not_started_again_after_a_configuration_error(self):
        home=Path('/Users/example')
        _,content=manage.service_files('mac',home/'data',home/'sync.toml',home)
        data=plistlib.loads(content)
        self.assertEqual(data['KeepAlive'],{'SuccessfulExit':False})
        with tempfile.TemporaryDirectory() as directory:
            for status,ends in ((78,0),(1,1),(0,0)):
                program=Path(directory)/'program';program.write_text(f'#!/bin/sh\nexit {status}\n');program.chmod(0o700)
                run=manage.subprocess.run([*data['ProgramArguments'][:3],str(program),'unused'])
                self.assertEqual(run.returncode,ends)

    def test_systemd_paths_are_not_shell_fragments(self):
        _,content=manage.service_files('linux',Path('/home/example/Sync Data'),Path('/home/example/100%config.toml'),Path('/home/example'))
        text=content.decode()
        self.assertIn('100%%config.toml',text)
        self.assertIn('ExecStart="/home/example/Sync Data/venv/bin/python" "/home/example/Sync Data/runtime/entry.py"',text)
        self.assertIn('UMask=0077',text)

    def test_systemd_service_stops_on_a_configuration_error_and_has_a_start_limit(self):
        home=Path('/home/example')
        for role,headless in (('participant',False),('relay',True),('participant',True)):
            target,content=manage.service_files('linux',home/'data',home/'c.toml',home,role,headless,{'PATH':'/usr/bin:/mnt/c/Windows'})
            text=content.decode()
            self.assertIn('RestartPreventExitStatus=78',text)
            self.assertIn('Restart=on-failure',text)
            self.assertIn('StartLimitBurst=5',text)
            self.assertIn('StartLimitIntervalSec=300',text)
            self.assertIn('Environment="PATH=/usr/bin:/mnt/c/Windows"',text)
            self.assertNotRegex(text,'@[A-Z]+@')
            self.assertEqual('graphical-session.target' in text,not headless)
            self.assertEqual(target.name,'browser-focus-sync-relay.service' if role=='relay' else 'browser-focus-sync.service')

    def test_a_value_is_never_read_as_a_placeholder(self):
        home=Path('/home/example')
        _,content=manage.service_files('linux',home/'@ENTRY@',home/'c.toml',home)
        self.assertIn('"/home/example/@ENTRY@/venv/bin/python"',content.decode())

    def test_config_requires_explicit_absolute_profile(self):
        with patch.object(cfg,'SETTINGS',{'linux':{'profile':'relative/profile'}}):
            with self.assertRaises(ValueError):cfg.profile('linux')

    def test_socket_path_can_reuse_an_existing_coordinator(self):
        with patch.object(cfg,'SETTINGS',{'paths':{'socket_path':'/run/user/1000/twilight-focus-sync.sock'}}):
            self.assertEqual(cfg.path('paths','socket_path'),Path('/run/user/1000/twilight-focus-sync.sock'))

    def test_inventory_reads_synthetic_session_without_urls(self):
        import lz4.block
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            session={'tabs':[{'zenSyncId':'a','entries':[{'url':'https://private.invalid'}]}],'spaces':[{'uuid':'s'}],'folders':[]}
            (root/'zen-sessions.jsonlz4').write_bytes(b'mozLz40\0'+lz4.block.compress(json.dumps(session).encode()))
            with patch.object(cfg,'profile',return_value=root):
                result=manage.inventory(cfg,'linux')
            self.assertEqual(result['tabIds'],['a'])
            self.assertNotIn('private.invalid',json.dumps(result))

    def test_empty_inventory_is_rejected(self):
        import lz4.block
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'zen-sessions.jsonlz4').write_bytes(b'mozLz40\0'+lz4.block.compress(b'{"tabs":[],"spaces":[]}'))
            with patch.object(cfg,'profile',return_value=root),self.assertRaises(ValueError):
                manage.inventory(cfg,'linux')

    def test_install_dry_run_cannot_start_services_or_write_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with patch.object(cfg,'DATA_DIR',root/'data'),patch.object(cfg,'profile',return_value=root),patch.object(manage.subprocess,'run') as run,patch.object(cfg,'prepare_directories') as prepare:
                manage.install(cfg,'linux',True)
                run.assert_not_called();prepare.assert_not_called()
                self.assertFalse((root/'data').exists())

    def test_install_refuses_existing_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with patch.object(cfg,'DATA_DIR',root),patch.object(cfg,'profile',return_value=root),patch.object(manage.subprocess,'run') as run:
                with self.assertRaisesRegex(ValueError,'already exists'):
                    manage.install(cfg,'linux',False)
                run.assert_not_called()



class UpdateTests(unittest.TestCase):
    """install --update and doctor --json on a synthetic installation; nothing is started."""

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        settings={'sync':{'multiparticipant':True,'relay':True,'participants':['host-a','host-b']}}
        self.state={'state':'inactive','result':None,'exitStatus':None}
        for item in (patch.object(cfg,'SETTINGS',settings),patch.object(cfg,'RELAY',True),patch.object(cfg,'MULTIPARTICIPANT',True),
                     patch.object(cfg,'PARTICIPANTS',('host-a','host-b')),patch.object(cfg,'_configured_participants',['host-a','host-b']),
                     patch.object(cfg,'DATA_DIR',self.root/'data'),patch.object(cfg,'STATE_DIR',self.root/'state'),
                     patch.object(manage.Path,'home',return_value=self.root/'home'),
                     patch.object(manage,'service_state',side_effect=lambda kind,target:{'startsWithSession':False,'sessionIsUp':True,**self.state}),
                     patch.object(manage.subprocess,'run',side_effect=self.fake_run)):
            item.start();self.addCleanup(item.stop)
        self.commands=[]

    def fake_run(self,command,**options):
        self.commands.append(command)
        if command[1:3]==['-m','venv']:
            scripts=Path(command[3])/'bin';scripts.mkdir(parents=True,exist_ok=True)
            (scripts/'python').write_text('');(scripts/'pip').write_text('')
        return manage.subprocess.CompletedProcess(command,0)

    def update(self):
        with patch('builtins.print') as printed:
            manage.install(cfg,'linux',False,update=True)
        return json.loads(printed.call_args.args[0])

    def problems(self):
        return [problem['kind'] for problem in manage.health(cfg,'linux')['problems']]

    def test_update_installs_then_changes_nothing_and_never_starts_anything(self):
        first=self.update()
        self.assertEqual(first['changed'],['runtime','environment','service'])
        self.assertEqual(first['role'],'relay')
        self.assertTrue((self.root/'data/runtime/entry.py').is_file())
        self.assertTrue((self.root/'home/.config/systemd/user/browser-focus-sync-relay.service').is_file())
        self.assertEqual(self.update()['changed'],[])
        self.assertFalse(any(word in command for command in self.commands for word in ('start','restart','enable','cmake')))

    def test_update_keeps_what_the_installation_holds(self):
        self.update()
        baseline=self.root/'data/active-baseline.json';baseline.write_text('kept')
        (self.root/'data/runtime/coordinator.py').write_text('damaged')
        self.assertEqual(self.update()['changed'],['runtime'])
        self.assertEqual(baseline.read_text(),'kept')
        self.assertTrue(manage.runtime_is_whole(self.root/'data/runtime'))

    def test_update_leaves_the_version_a_running_daemon_started_in_whole(self):
        self.update()
        link=self.root/'data/runtime'
        older=self.root/'data/runtimes/older';older.mkdir()
        (older/'sync_now.py').write_text('older helper')
        link.unlink();link.symlink_to('runtimes/older')
        self.assertEqual(self.update()['changed'],['runtime'])
        self.assertEqual((older/'sync_now.py').read_text(),'older helper')
        self.assertNotEqual(link.resolve(),older)
        self.assertTrue(manage.runtime_is_whole(link))

    def test_update_takes_over_a_runtime_folder_written_before_versions(self):
        plain=self.root/'data/runtime';plain.mkdir(parents=True)
        (plain/'coordinator.py').write_text('before versions')
        self.assertIn('runtime',self.update()['changed'])
        self.assertTrue(plain.is_symlink())
        kept=[folder for folder in (self.root/'data/runtimes').iterdir() if folder.name.startswith('before-versions-')]
        self.assertEqual((kept[0]/'coordinator.py').read_text(),'before versions')

    def test_doctor_names_each_problem_and_is_ok_without_one(self):
        self.assertEqual(self.problems(),['not-installed','service-not-installed'])
        self.update()
        self.assertEqual(manage.health(cfg,'linux'),{**manage.health(cfg,'linux'),'ok':True,'role':'relay','problems':[]})
        (self.root/'data/runtime/coordinator.py').write_text('older')
        self.assertEqual(self.problems(),['runtime-outdated'])
        self.update()
        service=self.root/'home/.config/systemd/user/browser-focus-sync-relay.service';service.write_text('older')
        self.assertEqual(self.problems(),['service-outdated'])
        self.update()
        self.state={'state':'failed','result':'exit-code','exitStatus':78}
        report=manage.health(cfg,'linux')
        self.assertEqual([problem['kind'] for problem in report['problems']],['service-failed'])
        self.assertIn('configuration error',report['problems'][0]['detail'])

    def test_doctor_says_when_the_running_daemon_predates_the_installed_runtime(self):
        self.update()
        self.state={'state':'active','result':'success','exitStatus':0}
        (self.root/'state').mkdir(exist_ok=True)
        record=self.root/'state/daemon.json'
        record.write_text(json.dumps({'pid':manage.os.getpid(),'codeDir':str((self.root/'data/runtime').resolve())}))
        self.assertEqual(self.problems(),[])
        record.write_text(json.dumps({'pid':manage.os.getpid(),'codeDir':str(self.root/'data/runtimes/older')}))
        self.assertEqual(self.problems(),['restart-needed'])
        # A daemon that left no record may be one started before the update: it is not passed as current.
        record.unlink()
        report=manage.health(cfg,'linux')
        self.assertIsNone(report['daemon']['runsInstalledRuntime'])
        self.assertEqual([problem['kind'] for problem in report['problems']],['restart-needed'])
        self.assertIn('left no record',report['problems'][0]['detail'])

    def test_doctor_says_when_a_service_set_to_start_is_down(self):
        self.update()
        self.state={'state':'inactive','result':'success','exitStatus':0,'startsWithSession':False}
        self.assertEqual(self.problems(),[])
        self.state['startsWithSession']=True
        self.assertEqual(self.problems(),['service-stopped'])
        self.state['sessionIsUp']=False
        self.assertEqual(self.problems(),[])

    def test_update_refuses_a_runtime_folder_from_before_versions_while_its_daemon_runs(self):
        plain=self.root/'data/runtime';plain.mkdir(parents=True)
        (plain/'coordinator.py').write_text('before versions')
        self.state={'state':'active','result':'success','exitStatus':0,'startsWithSession':True}
        with self.assertRaisesRegex(ValueError,'stop the service'):
            self.update()
        self.assertEqual((plain/'coordinator.py').read_text(),'before versions')
        self.assertFalse(plain.is_symlink())

    def test_a_change_to_the_requirements_is_a_version_of_its_own(self):
        self.update()
        before=manage.os.readlink(self.root/'data/runtime')
        later=self.root/'later-checkout'
        for folder in ('runtime','templates'):
            shutil.copytree(manage.ROOT/folder,later/folder)
        (later/'requirements.txt').write_text('other==1\n')
        with patch.object(manage,'ROOT',later):
            self.assertEqual(self.update()['changed'],['runtime','environment'])
        self.assertNotEqual(manage.os.readlink(self.root/'data/runtime'),before)

    def test_an_environment_cut_short_while_it_was_made_is_made_again(self):
        self.update()
        (self.root/'data/venv/requirements.sha256').unlink()
        self.assertEqual(self.problems(),['runtime-outdated'])
        self.commands.clear()
        self.assertEqual(self.update()['changed'],['environment'])
        self.assertTrue(any(command[1:3]==['-m','venv'] for command in self.commands))
        self.assertEqual(self.problems(),[])

    def test_a_change_to_the_requirements_leaves_the_environment_of_a_running_daemon_as_it_was(self):
        self.update()
        data=self.root/'data'
        older_runtime=(data/'runtime').resolve();older_environment=(data/'venv').resolve()
        self.assertEqual((older_runtime/'venv').resolve(),older_environment)
        held={path:path.read_bytes() for path in older_environment.rglob('*') if path.is_file()}
        later=self.root/'later-checkout'
        for folder in ('runtime','templates'):
            shutil.copytree(manage.ROOT/folder,later/folder)
        (later/'requirements.txt').write_text('other==1\n')
        self.commands.clear()
        with patch.object(manage,'ROOT',later):
            self.update()
            self.assertTrue(manage.runtime_is_whole(data/'runtime'))
        # The folder a daemon started in still names the environment it started in, untouched.
        self.assertEqual((older_runtime/'venv').resolve(),older_environment)
        self.assertEqual({path:path.read_bytes() for path in older_environment.rglob('*') if path.is_file()},held)
        self.assertFalse(any(str(older_environment) in str(word) for command in self.commands for word in command))
        self.assertNotEqual((data/'venv').resolve(),older_environment)
        self.assertEqual((data/'runtime/venv').resolve(),(data/'venv').resolve())

    def test_a_repair_cut_short_leaves_the_folder_a_daemon_runs_from(self):
        self.update()
        version=(self.root/'data/runtime').resolve()
        (version/'coordinator.py').write_text('damaged')
        write=manage.write_if_changed
        def cut_short(target,content,mode):
            self.assertTrue((version/'sync_now.py').is_file())
            if target.name=='structure.py':
                raise KeyboardInterrupt
            return write(target,content,mode)
        with patch.object(manage,'write_if_changed',side_effect=cut_short),patch.object(manage.shutil,'rmtree') as removed,self.assertRaises(KeyboardInterrupt):
            self.update()
        removed.assert_not_called()
        self.assertEqual((self.root/'data/runtime').resolve(),version)
        self.assertEqual(sorted(path.name for path in version.iterdir()),sorted([*manage.RUNTIME_FILES,'venv']))
        self.assertEqual(self.update()['changed'],[])

    def test_update_takes_over_an_environment_folder_written_before_versions(self):
        plain=self.root/'data/venv';(plain/'bin').mkdir(parents=True)
        (plain/'bin/python').write_text('before versions')
        self.assertIn('environment',self.update()['changed'])
        self.assertTrue(plain.is_symlink())
        kept=[folder for folder in (self.root/'data/venvs').iterdir() if folder.name.startswith('before-versions-')]
        self.assertEqual((kept[0]/'bin/python').read_text(),'before versions')

    def test_update_refuses_an_environment_folder_from_before_versions_while_its_daemon_runs(self):
        self.update()
        link=self.root/'data/venv';environment=link.resolve()
        link.unlink();environment.rename(link)
        self.state={'state':'active','result':'success','exitStatus':0,'startsWithSession':True}
        with self.assertRaisesRegex(ValueError,'stop the service'):
            self.update()
        self.assertFalse(link.is_symlink())

    def test_doctor_reports_a_wrong_configuration_instead_of_failing(self):
        with patch.object(cfg,'PARTICIPANTS',()):
            report=manage.health(cfg,'linux')
        self.assertFalse(report['ok'])
        self.assertEqual([problem['kind'] for problem in report['problems']],['config'])


class ServiceStateTests(unittest.TestCase):
    """What the service manager's answer is read as; the manager itself is not asked."""

    def test_launchd_reads_a_job_down_after_a_failing_exit_as_failed(self):
        def launchctl(text,returncode=0):
            return patch.object(manage.subprocess,'run',return_value=types.SimpleNamespace(returncode=returncode,stdout=text))
        target=Path('io.github.browser-focus-sync.plist')
        with launchctl('\tstate = running\n\tpid = 7\n\tlast exit code = 1\n'):
            self.assertEqual(manage.service_state('mac',target)['state'],'active')
        with launchctl('\tstate = not running\n\tlast exit code = 1\n'):
            self.assertEqual(manage.service_state('mac',target)['state'],'failed')
        with launchctl('\tstate = not running\n\tlast exit code = 0\n'):
            down=manage.service_state('mac',target)
        self.assertEqual((down['state'],down['startsWithSession']),('inactive',True))
        with launchctl('',returncode=113):
            self.assertEqual(manage.service_state('mac',target)['startsWithSession'],False)

    def test_systemd_reads_whether_the_session_the_unit_starts_with_is_up(self):
        target=Path('browser-focus-sync.service')
        shown='ActiveState=inactive\nResult=success\nExecMainStatus=0\nUnitFileState=enabled\nWantedBy=graphical-session.target\n'
        for session_returncode,session_is_up in ((0,True),(3,False)):
            asked=[]
            def systemctl(command,**_):
                asked.append(command)
                if 'show' in command:return types.SimpleNamespace(returncode=0,stdout=shown)
                return types.SimpleNamespace(returncode=session_returncode,stdout='')
            with patch.object(manage.subprocess,'run',side_effect=systemctl):
                state=manage.service_state('linux',target)
            self.assertEqual((state['state'],state['startsWithSession'],state['sessionIsUp']),('inactive',True,session_is_up))
            self.assertEqual(asked[1],['systemctl','--user','is-active','--quiet','graphical-session.target'])


if __name__=='__main__':unittest.main()
