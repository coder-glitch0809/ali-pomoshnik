"""YouTube OAuth and explicit private uploads from the local creative studio."""
import base64
import hashlib
import json
import secrets
import threading
import time
from urllib.parse import urlencode, urlparse
import httpx
from .config import config

REDIRECT = 'http://localhost:8000/api/youtube/callback'
SCOPES = 'https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly'
_pending = {}
_lock = threading.Lock()


def _read(name):
    try:
        return json.loads((config.data_dir / name).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _save(name, data):
    path = config.data_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data), encoding='utf-8')
    temp.replace(path)


def status():
    credentials = _read('youtube_client.json')
    token = _read('youtube_token.json')
    return {'configured': bool(credentials.get('client_id')), 'connected': bool(token.get('refresh_token')),
            'channel': token.get('channel'), 'target': '@novichok567', 'redirect_uri': REDIRECT}


def configure(data):
    client = data.get('web') or data.get('installed') or {}
    if not isinstance(client, dict) or not str(client.get('client_id', '')).endswith('.apps.googleusercontent.com') or not client.get('client_secret'):
        raise ValueError('Google Cloud’dan yuklangan OAuth client JSON fayli kerak')
    with _lock:
        _pending.clear()
        _save('youtube_client.json', {k: client[k] for k in ('client_id', 'client_secret')})
        _save('youtube_token.json', {})
    return status()


def begin():
    client = _read('youtube_client.json')
    if not client.get('client_id'):
        raise ValueError('Avval YouTube Data API yoqilgan Google OAuth client JSON faylini shu panelda saqlang')
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    with _lock:
        _pending.clear()
        _pending[state] = (time.time(), verifier)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    return {'url': 'https://accounts.google.com/o/oauth2/v2/auth?' + urlencode({
        'client_id': client['client_id'], 'redirect_uri': REDIRECT, 'response_type':'code',
        'scope': SCOPES, 'state':state, 'access_type':'offline', 'prompt':'consent',
        'code_challenge':challenge, 'code_challenge_method':'S256'})}


def finish(state, code):
    with _lock:
        pending = _pending.pop(state, None)
    if not pending or time.time()-pending[0] > 600 or not code:
        raise ValueError('YouTube ulanish so‘rovi eskirgan. Qaytadan ulang.')
    client = _read('youtube_client.json')
    with httpx.Client(timeout=30) as http:
        response = http.post('https://oauth2.googleapis.com/token', data={**client,
            'code':code, 'code_verifier':pending[1], 'redirect_uri':REDIRECT, 'grant_type':'authorization_code'})
        if response.status_code != 200:
            raise ValueError('Google ruxsatni tasdiqlamadi. OAuth sozlamalari va redirect manzilini tekshiring.')
        token = response.json()
        channels = http.get('https://www.googleapis.com/youtube/v3/channels',
            params={'part':'snippet', 'mine':'true'}, headers={'Authorization':'Bearer '+token['access_token']})
        if channels.status_code != 200:
            raise ValueError('YouTube kanalini tekshirib bo‘lmadi. YouTube Data API v3 yoqilganini tekshiring.')
        matches = [c for c in channels.json().get('items', [])
                   if c.get('snippet', {}).get('customUrl', '').lstrip('@').casefold() == 'novichok567']
        if len(matches) != 1:
            raise ValueError('Tanlangan akkaunt @novichok567 kanaliga tegishli emas. To‘g‘ri kanal bilan qayta kiring.')
        if not token.get('refresh_token'):
            raise ValueError('Doimiy ulanish ruxsati olinmadi. Qayta ulang.')
        token['channel'] = {'id':matches[0]['id'], 'title':matches[0]['snippet']['title'], 'handle':'@novichok567'}
        token['expires_at'] = time.time() + token.get('expires_in', 3600)
        with _lock:
            _save('youtube_token.json', token)
    return status()


def _access():
    with _lock:
        token = _read('youtube_token.json')
        if not token.get('refresh_token'):
            raise ValueError('Avval YouTube kanalini ulang')
        if time.time() >= token.get('expires_at', 0)-60:
            response = httpx.post('https://oauth2.googleapis.com/token', timeout=30,
                data={**_read('youtube_client.json'), 'refresh_token':token['refresh_token'], 'grant_type':'refresh_token'})
            if response.status_code != 200:
                raise ValueError('YouTube ruxsati eskirgan. Kanalni qayta ulang.')
            token.update(response.json())
            token['expires_at'] = time.time() + token.get('expires_in', 3600)
            _save('youtube_token.json', token)
        return token['access_token']


def upload(job_id):
    from . import creative_video as studio, outbox
    job = studio.get(job_id)
    if not job or job.get('status') != 'done':
        raise ValueError('Avval video tayyor bo‘lsin')
    path = outbox.resolve(job.get('video', ''))
    if not path:
        raise ValueError('MP4 fayli topilmadi')
    token = _access()
    with studio._lock:
        current = studio._jobs[job_id]
        if current.get('youtube_url'):
            return {'url': current['youtube_url']}
        if current.get('youtube_status') in ('uploading', 'unknown'):
            raise ValueError('Yuklash bajarilmoqda yoki natija noma’lum. Takrorlashdan oldin YouTube Studio’ni tekshiring.')
        current['youtube_status'] = 'uploading'
    studio._update(job_id)
    attempted = False
    try:
        story = job.get('story') or {}
        with httpx.Client(timeout=300) as http:
            response = http.post('https://www.googleapis.com/upload/youtube/v3/videos',
                params={'uploadType':'resumable', 'part':'snippet,status'},
                headers={'Authorization':'Bearer '+token, 'X-Upload-Content-Type':'video/mp4',
                         'X-Upload-Content-Length':str(path.stat().st_size)},
                json={'snippet':{'title':str(story.get('title') or 'Ali video')[:100],
                                 'description':str(story.get('caption') or '')[:4500]},
                      'status':{'privacyStatus':'private'}})
            url = response.headers.get('location', '')
            parsed = urlparse(url)
            if response.status_code not in (200, 201) or parsed.scheme != 'https' or parsed.hostname != 'www.googleapis.com':
                raise ValueError('YouTube yuklashni boshlamadi. Kanal ruxsati va API limitini tekshiring.')
            def chunks():
                with path.open('rb') as stream:
                    while chunk := stream.read(1024*1024):
                        yield chunk
            attempted = True
            result = http.put(url, content=chunks(), headers={'Content-Type':'video/mp4','Content-Length':str(path.stat().st_size)})
            if result.status_code not in (200, 201) or not result.json().get('id'):
                raise ValueError('YouTube yuklash natijasini tasdiqlamadi. YouTube Studio’ni tekshiring.')
            link = 'https://www.youtube.com/watch?v=' + result.json()['id']
            studio._update(job_id, youtube_status='uploaded', youtube_url=link)
            return {'url':link}
    except Exception:
        studio._update(job_id, youtube_status='unknown' if attempted else 'error')
        raise ValueError('YouTube yuklanmadi yoki natija tasdiqlanmadi. Kanal va YouTube Studio’ni tekshiring.') from None
