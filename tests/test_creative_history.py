import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from urllib.parse import urlparse, parse_qs
import test_runtime
from fastapi.testclient import TestClient
from runtime import app
from ali import creative_video as studio, youtube_account as youtube, local_ai
from ali.config import config

JOB = 'b'*32


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patches = [patch.object(config,'data_dir',self.root),patch.dict(studio._jobs,{},clear=True)]
        for p in self.patches: p.start()

    def tearDown(self):
        for p in reversed(self.patches): p.stop()
        self.temp.cleanup()

    def prepared(self):
        studio._jobs[JOB] = {'id':JOB,'status':'done','format':'16:9','story':{
            'title':'6-qism: Do‘kon','style':'Anime','character':'Jasur, red shirt',
            'scenes':[{'voice':'Oxirgi mahsulot sotildi','image':'shop'}]}}
        studio._update(JOB)

    def test_history_restores_legacy_project_and_next_episode(self):
        self.prepared()
        studio._jobs.clear()
        self.assertEqual(studio.history()[0]['episode'],6)
        with patch.object(local_ai,'access',return_value=True),patch.object(local_ai,'connected',return_value=['codex']),patch.object(studio.threading,'Thread'):
            child = studio.continue_episode(JOB,'Yangi mijoz kelsin')
        job=studio.get(child)
        self.assertEqual((job['episode'],job['parent_id'],job['format']),(7,JOB,'16:9'))
        self.assertEqual(len(studio.history()),2)
        with patch.object(local_ai,'ask_pro',return_value=None) as ask:
            studio._run(child,job['idea'],'Anime','16:9',False)
        prompt=ask.call_args.args[0]
        self.assertIn('Jasur, red shirt',prompt)
        self.assertIn('7-qism',prompt)

    def test_routes_auth_and_csrf(self):
        self.prepared()
        client=TestClient(app)
        self.assertEqual(client.get('/api/creative-history').status_code,401)
        self.assertEqual(client.get('/api/youtube/status').status_code,401)
        with patch('runtime.is_authed',return_value=True),patch('runtime.foreign_origin',return_value=True):
            self.assertEqual(client.post('/api/youtube/connect').status_code,403)
            self.assertEqual(client.post(f'/api/creative-video/{JOB}/continue',json={}).status_code,403)
        with patch('runtime.is_authed',return_value=True):
            self.assertEqual(client.get('/api/creative-history').json()['items'][0]['id'],JOB)

    def test_oauth_requires_configuration_and_state(self):
        with self.assertRaises(ValueError): youtube.begin()
        youtube.configure({'installed':{'client_id':'fixture.apps.googleusercontent.com','client_secret':'test-secret'}})
        query=parse_qs(urlparse(youtube.begin()['url']).query)
        self.assertEqual(query['code_challenge_method'],['S256'])
        self.assertNotIn('test-secret',json.dumps(youtube.status()))
        with patch.object(youtube.httpx,'Client') as http:
            with self.assertRaises(ValueError): youtube.finish('wrong','code')
        http.assert_not_called()

    def test_wrong_youtube_channel_is_not_saved(self):
        youtube.configure({'installed':{'client_id':'fixture.apps.googleusercontent.com','client_secret':'test-secret'}})
        state=parse_qs(urlparse(youtube.begin()['url']).query)['state'][0]
        http=Mock();http.__enter__=Mock(return_value=http);http.__exit__=Mock(return_value=False)
        http.post.return_value=Mock(status_code=200,json=lambda:{'access_token':'test','refresh_token':'refresh'})
        http.get.return_value=Mock(status_code=200,json=lambda:{'items':[{'id':'wrong','snippet':{'customUrl':'@wrong'}}]})
        with patch.object(youtube.httpx,'Client',return_value=http):
            with self.assertRaises(ValueError): youtube.finish(state,'code')
        self.assertFalse(youtube.status()['connected'])

    def test_private_upload_and_duplicate_guard(self):
        from ali import outbox
        self.prepared()
        path=self.root/'clip.mp4';path.write_bytes(b'mp4')
        http=Mock();http.__enter__=Mock(return_value=http);http.__exit__=Mock(return_value=False)
        http.post.return_value=Mock(status_code=200,headers={'location':'https://www.googleapis.com/upload/session'})
        http.put.return_value=Mock(status_code=200,json=lambda:{'id':'video123'})
        with patch.object(youtube,'_access',return_value='test'),patch.object(outbox,'resolve',return_value=path),patch.object(youtube.httpx,'Client',return_value=http):
            first=youtube.upload(JOB)
            self.assertEqual(youtube.upload(JOB),first)
        self.assertEqual(http.post.call_args.kwargs['json']['status']['privacyStatus'],'private')
        http.put.assert_called_once()
