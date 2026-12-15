"""WSL/Windows node lifecycle and real DDS recognition with a fixture worker."""
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from ament_index_python.packages import get_package_prefix


def main():
    root = Path(__file__).resolve().parents[3]
    opener = build_opener(ProxyHandler({}))
    with tempfile.TemporaryDirectory(prefix='voice-detect-smoke-') as folder:
        temp = Path(folder)
        root_voice = root.parent / 'voice-detect'
        config = temp / 'live.json'
        config.write_text(json.dumps({'enable_speaker_recognition': True, 'enable_localization': False,
                                      'database': str(temp / 'missing-profile.json'), 'devices': []}))
        database = temp / 'workbench.sqlite3'
        with sqlite3.connect(f"file:{root / 'data/workbench.sqlite3'}?mode=ro", uri=True) as source:
            with sqlite3.connect(database) as target:
                source.backup(target)
                target.execute("UPDATE objects SET location=home_location")
        env = dict(os.environ, ROS_DOMAIN_ID='98', PROJECT_A_DB=str(database), XDG_STATE_HOME=folder,
                   PROJECT_A_VOICE_DETECT_CONFIG=str(config))
        processes = []

        def launch(*args):
            processes.append(subprocess.Popen(args, env=env, start_new_session=True))

        def api(path, data=None, port=19165):
            req = Request(f'http://127.0.0.1:{port}' + path,
                          data=None if data is None else json.dumps(data).encode(),
                          headers={'Content-Type': 'application/json', 'X-Workbench': '1', 'X-Arm-Sim': '1'})
            with opener.open(req, timeout=15) as response:
                return json.load(response)

        def control(node, action='start', **settings):
            return api('/api/control', dict(node=node, action=action, **settings))

        def until(check, timeout=40):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    if result := check():
                        return result
                except OSError:
                    pass
                time.sleep(.15)
            state = api('/api/state')
            raise AssertionError((state['nodes'], state['speaker']))

        def observation():
            return api('/api/state')['speaker']['observation']

        try:
            launch('ros2', 'run', 'project_a_llm', 'admin', '--ros-args', '-p', 'port:=19165',
                   '-p', 'chat_port:=19167', '-p', 'arm_port:=19168')
            until(lambda: api('/api/state'))
            page = opener.open('http://127.0.0.1:19165/', timeout=10).read().decode()
            assert all(label in page for label in ('正式節點', '模擬節點', '監控節點', 'liveSpeakerForm'))
            control('voice_detect')
            until(lambda: observation().get('status') == 'error')
            assert 'Enroll' in observation()['reason'], observation()
            try:
                control('mock_speaker')
                raise AssertionError('Mock producer should be blocked')
            except HTTPError as error:
                assert error.code == 400
            control('voice_detect', 'stop')
            until(lambda: not api('/api/state')['nodes']['voice_detect']['online'])
            print('PASS admin -> upstream ROS -> Windows worker, missing profiles, conflict and stop', flush=True)

            # Give the admin only test metadata for profile mapping. The real worker
            # has stopped and the substitute below supplies the recognized profile ID.
            profile = temp / 'fixture-profiles.json'
            model = json.loads((root_voice / 'models/model_info.json').read_text())
            profile.write_text(json.dumps(dict(schema=1, model_sha256=model['sha256'], speakers={'fixture-profile': {}})))
            config.write_text(json.dumps(dict(database=str(profile), devices=[0], enable_localization=False)))

            # Feed timed Windows-worker-shaped feature records through the upstream ROS executable.
            silence = temp / 'silence'
            side_file = temp / 'side'
            side_file.write_text('A')
            fixture = '''import json, sys, time
from pathlib import Path
silence = Path(sys.argv[1])
side_file = Path(sys.argv[2])
try:
    while True:
        side = side_file.read_text().strip()
        recognition = (dict(status='unknown', user_id='') if silence.exists() else
            dict(status='recognized', user_id='fixture-profile' if side == 'A' else 'U_B', score=.9, score_gap=.2,
                 threshold=.65, scores={'fixture-profile': .9, 'another-profile': .7}))
        print(json.dumps(dict(kind='features', data=dict(timestamp=time.time(), source='voice_detect',
            recognition=recognition,
            direction=dict(status='ok', work_area=side)))), flush=True)
        time.sleep(.3)
except KeyboardInterrupt:
    pass
'''
            executable = Path(get_package_prefix('voice_detect_node')) / 'lib/voice_detect_node/speaker_identity'
            launch(str(executable), '--ros-args', '-p',
                   'worker_command:=' + json.dumps([sys.executable, '-u', '-c', fixture, str(silence), str(side_file)]))
            until(lambda: observation().get('user_id') == 'fixture-profile' and observation().get('score') == .9)
            assert observation()['azimuth_deg'] is None
            assert observation()['score'] == .9
            assert observation()['scores'] == {'fixture-profile': .9, 'another-profile': .7}
            control('state', mode='arm_simulation')
            control('arm_sim')
            control('chat')
            until(lambda: api('/api/state', port=19168)['snapshot_available'])
            live = api('/api/voice-detect')
            assert live['profile_ids'] == ['fixture-profile'] and live['users']
            update = dict(settings=dict(live['settings'], threshold=.72, margin=.12),
                          devices=[0, 1, 2, 3], enable_localization=True,
                          device_endpoints=['endpoint-a', 'endpoint-b', 'endpoint-c', 'endpoint-d'],
                          array_config='config/array_level.json', profile_map={'fixture-profile': 'U_A'},
                          level_reference_dbfs=[-59, -61, -60, -61], level_trim_db=[0, 1.5, 0, -0.5])
            try:
                api('/api/voice-detect', dict(update, profile_map={'fixture-profile': 'not-a-user'}))
                raise AssertionError('Unregistered mapping should fail')
            except HTTPError as error:
                assert error.code == 400
            saved = api('/api/voice-detect', update)
            assert saved['settings']['threshold'] == .72 and saved['profile_map']['fixture-profile'] == 'U_A'
            assert saved['enable_localization'] and saved['devices'] == [0, 1, 2, 3]
            assert saved['device_endpoints'] == update['device_endpoints']
            assert saved['level_trim_db'] == update['level_trim_db']
            stored = json.loads(config.read_text())
            assert stored['level_reference_dbfs'] == [-59, -62.5, -60, -60.5]
            assert stored['devices_from_ui_pairing'] is False
            # Mapping-only save keeps device settings and does not need a node restart.
            try:
                api('/api/voice-detect/profile-map', dict(profile_map={'fixture-profile': 'not-a-user'}))
                raise AssertionError('Unregistered mapping should fail')
            except HTTPError as error:
                assert error.code == 400
            assert api('/api/voice-detect/profile-map', dict(profile_map={}))['profile_map'] == {}
            remapped = api('/api/voice-detect/profile-map', dict(profile_map={'fixture-profile': 'U_A'}))
            assert remapped['profile_map'] == {'fixture-profile': 'U_A'} and remapped['devices'] == [0, 1, 2, 3]
            assert json.loads(config.read_text())['level_trim_db'] == update['level_trim_db']
            page = opener.open('http://127.0.0.1:19165/', timeout=10).read().decode()
            assert all(label in page for label in (
                'liveResult', 'saveProfileMap', 'voiceCompass', 'liveCoordMode',
                'loadMi305Preset', 'A → 左交付區',
            ))
            geo_saved = api('/api/voice-detect', dict(
                update,
                capture_mode='exclusive',
                localization_method='speech_level',
                speaker_input_order=['B', 'A'],
                extra_settings=dict(speaker_min_speech_seconds=0.45, speech_gap_seconds=0.8, vad_mode=1),
                geometry=dict(
                    coordinate_mode='array_m',
                    measured=True,
                    array_origin=[0.181545, 0.07604, 0.0748],
                    positions=[
                        [0.47339, 0.3766, 0.2353],
                        [-0.1083, 0.38581, 0.0748],
                        [-0.1137, -0.23096, 0.0748],
                        [0.47479, -0.22729, 0.0748],
                    ],
                    clock_jump_samples=256,
                    max_extrapolation_seconds=30,
                ),
            ))
            assert geo_saved['geometry']['array_origin'] == [0.181545, 0.07604, 0.0748]
            assert len(geo_saved['geometry']['positions']) == 4
            assert geo_saved['speaker_input_order'] == ['B', 'A']
            assert geo_saved['apply_status'] == 'saved' and geo_saved['saved_at'] > 0
            reread = api('/api/voice-detect')
            for field in ('devices', 'device_endpoints', 'geometry', 'level_reference_dbfs',
                          'level_trim_db', 'users', 'saved_at'):
                assert reread[field] == geo_saved[field], field
            print('PASS calibration save/readback: pairing, geometry, gain and save confirmation', flush=True)
            assert api('/api/speaker-source', dict(source='voice_detect'))['source'] == 'voice_detect'
            sid = until(lambda: api('/api/session', {'user_id': 'U_B'}, port=19167))['session_id']

            def chat_state():
                return api('/api/state?session_id=' + sid, port=19167)

            until(lambda: (state := chat_state())['service_ready']
                  and state['speaker_observation'].get('user_id') == 'fixture-profile', timeout=65)
            def chat(text):
                tid = api('/api/chat', dict(session_id=sid, text=text), port=19167)['turn_id']
                state = until(lambda: current if not (current := chat_state())['busy'] else None, timeout=140)
                return state, [event for event in state['events'] if event.get('turn_id') == tid]

            state, events = chat('給我一支筆。')
            turn = state['turns'][-1]
            assert turn['actor'] == 'U_A' and turn['speaker_context']['azimuth_deg'] is None, turn
            assert turn['speaker_context']['profile_id'] == 'fixture-profile', turn
            assert 'scores' not in turn['speaker_context']
            assert state['speaker_diagnostics']['scores']['another-profile'] == .7
            assert any(event['kind'] == 'delivery_direction' and event['target_location'] == 'Place_L'
                       for event in events), events
            assert any(event['kind'] == 'action_result'
                       and event['result']['execution'] == 'simulated_completed' for event in events), turn

            side_file.write_text('B')
            until(lambda: chat_state()['speaker_observation'].get('user_id') == 'U_B'
                  and chat_state()['speaker_observation'].get('delivery_location') == 'Place_R')
            state, events = chat('可以給我我的立可帶嗎？')
            assert state['turns'][-1]['actor'] == 'U_B'
            assert any(event['kind'] == 'delivery_direction' and event['target_location'] == 'Place_R'
                       for event in events), events
            with sqlite3.connect(database) as db:
                assert db.execute("SELECT location FROM objects WHERE object_id='P01'").fetchone() == ('Place_L',)
                assert db.execute("SELECT location FROM objects WHERE object_id='CT01'").fetchone() == ('Place_R',)

            side_file.write_text('')
            until(lambda: chat_state()['speaker_observation'].get('user_id') == 'U_B'
                  and chat_state()['speaker_observation'].get('delivery_location') == '')
            state, events = chat('給我筆芯盒。')
            assert '左交付區還是右交付區' in state['turns'][-1]['final'], state['turns'][-1]
            assert not any(event['kind'] == 'arm_dispatch' for event in events), events

            api('/api/identity', dict(session_id=sid, user_id='U_A', bypass_speaker_identity=True), port=19167)
            state, events = chat('把我的橡皮擦放到交付區。')
            assert state['turns'][-1]['actor'] == 'U_A' and state['turns'][-1]['speaker_context'] is None
            assert '左交付區還是右交付區' in state['turns'][-1]['final']
            assert not any(event['kind'] == 'delivery_direction' for event in events), events
            api('/api/identity', dict(session_id=sid, bypass_speaker_identity=False), port=19167)
            recognized_at = state['speaker_observation']['timestamp']
            silence.touch()
            cleared = until(lambda: (result if result.get('user_id') == '' and
                result.get('timestamp', 0) > recognized_at else None)
                if (result := chat_state()['speaker_observation']) else None)
            assert cleared['azimuth_deg'] is None
            assert api('/api/state')['speaker']['last_scored']['scores']['another-profile'] == .7
            print('PASS official identity and areas A/B -> Jarvis -> left/right simulated deliveries; bypass and unknown check', flush=True)
        finally:
            for proc in reversed(processes):
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGINT)
            for proc in processes:
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()


if __name__ == '__main__':
    main()
