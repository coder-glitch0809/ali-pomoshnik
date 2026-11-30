"""Ali serveri: veb-sayt (telefon va kompyuter) + Telegram bot.

    python server.py
    Kompyuterda:  http://localhost:8000
    Telefonda:    tunnel.bat ishga tushiring (HTTPS havola beradi - mikrofon uchun kerak)
    Telegram:     .env da TELEGRAM_BOT_TOKEN bo'lsa, bot avtomatik ishga tushadi
"""
import asyncio
import httpx
import html
import logging
import re
import socket
import threading
import time
from urllib.parse import urlsplit
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from ali import agents, auth, autopilot, plugins, providers, scheduler, tts
from ali.config import ROOT, config
from ali.hub import hub
from ali.memory import memory
from ali.monitor import monitor
from ali.service import AskError, brain, run_ask, team

WEB = ROOT / "web"
COOKIE = "ali_token"

logging.basicConfig(
    filename=config.log_path, level=logging.INFO, encoding="utf-8",
    format="%(asctime)s %(name)s %(levelname)s: %(message)s",
)
log = logging.getLogger("ali.server")
# httpx logs contain Telegram's token-bearing request URLs.
logging.getLogger("httpx").setLevel(logging.WARNING)


def is_authed(cookies) -> bool:
    return auth.check_token(cookies.get(COOKIE, ""))


async def json_object(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="JSON formati noto‘g‘ri")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON obyekt yuborilishi kerak")
    return body


# --- Ilova ---
@asynccontextmanager
async def lifespan(_app):
    from ali import instance
    if not instance.acquire():  # ikkinchi nusxa botni "o'g'irlab", tugmalar yo'qolardi - hech narsa boshlamay chiqamiz
        print(f"  {config.assistant_name} allaqachon ishlayapti (data/ali.lock) - ikkinchi nusxa ishga tushmaydi.")
        raise RuntimeError("Ali allaqachon ishlayapti")
    hub.loop = asyncio.get_running_loop()
    from ali import watchdog
    watchdog.start(hub.loop)  # asosiy oqim 2 daqiqa qotsa - avtoyuklash Ali'ni qayta ishga tushiradi
    scheduler.start(hub.notify)
    autopilot.start(brain)
    from ali import cloud
    cloud.start()  # xotiraning Firebase'dagi nusxasi (kalit bo'lsa)
    from ali import obsidian
    obsidian.start()  # xotira Obsidian omborida (Ali papkasi), o'rnatilgan bo'lsa
    from ali import schedule
    schedule.start(hub.notify)  # dars jadvali: kun rejasi va darsdan oldin ogohlantirish
    from ali import content_plan
    content_plan.start(hub.notify)  # kontent reja: kunlik va belgilangan soatda eslatma
    from ali import self_upgrade
    # yarim qolgan kuchaytirish - bot ulangach (30 s) egasiga aytiladi
    threading.Thread(target=lambda: (time.sleep(30), self_upgrade.interrupted(hub.notify)), daemon=True).start()
    from ali import studio_flow
    studio_flow.start_watch(hub.notify)  # kreativ video: @kanalga tashlangan rasmlar brifga olinadi
    from ali import tunnel
    tunnel.start()  # telefondan istalgan joydan kirish (Cloudflare tunnel) - manzil Telegram tugmasiga yoziladi
    bot = None
    if config.telegram_token:
        from ali.telegram_bot import TelegramBot
        bot = TelegramBot()
        try:
            await bot.start()
        except Exception as e:
            log.exception("Telegram bot ishga tushmadi")
            print(f"  Telegram:    xato - {e}")
            bot = None
    multik_bot = None
    if config.multik_bot_token:
        from ali.multik_bot import MultikBot
        multik_bot = MultikBot()
        try:
            await multik_bot.start()
        except Exception as e:
            log.exception("Multik Telegram bot ishga tushmadi")
            print(f"  Multik bot:  xato - {e}")
            multik_bot = None
    try:
        yield
    finally:
        if multik_bot:
            await multik_bot.stop()
        if bot:
            await bot.stop()
        hub.loop = None
        instance.release()


app = FastAPI(title="Ali", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=WEB), name="static")
from fastapi.middleware.gzip import GZipMiddleware  # noqa: E402 - JS/CSS/HTML siqiladi: tunnel orqali 3-4 baravar kam
app.add_middleware(GZipMiddleware, minimum_size=800)


@app.middleware("http")
async def fresh_assets(request: Request, call_next):
    """Brauzer sahifa va JS/CSS ning eski nusxasini ko'rsatmasin: har safar serverdan tekshiradi (o'zgarmagan
    bo'lsa 304 - tez). Aks holda yangilanishdan keyin localhost va boshqa manzillarda sayt har xil ko'rinadi."""
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static/") and request.url.query.startswith("v="):
        # sahifa fayllarni versiya (o'zgargan vaqti) bilan so'raydi - telefon ularni qayta so'ramaydi, yangilansa versiya o'zgaradi
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path.startswith("/static/") or path in ("/", "/miniapp", "/login"):
        response.headers["Cache-Control"] = "no-cache"
    return response


_STATIC = re.compile(r'(src|href)="/static/([^"?#]+)"')


def versioned(name: str) -> HTMLResponse:
    """HTML ichidagi /static/... havolalariga ?v=<o'zgargan vaqti> qo'shiladi."""
    text = (WEB / name).read_text(encoding="utf-8")

    def ver(m):
        f = WEB / m.group(2)
        return f'{m.group(1)}="/static/{m.group(2)}?v={int(f.stat().st_mtime)}"' if f.is_file() else m.group(0)
    return HTMLResponse(_STATIC.sub(ver, text), headers={"Cache-Control": "no-cache"})

from ali.mobile_api import router as mobile_router  # noqa: E402 - telefon ilovasi API'si
app.include_router(mobile_router)


@app.get("/healthz")
async def health():
    return {"ok": True}


@app.get("/")
async def index(request: Request):
    if not is_authed(request.cookies):
        return RedirectResponse("/login")
    return versioned("index.html")


@app.get("/privacy")
async def privacy_page():
    # App Store va Play Market talab qiladigan maxfiylik siyosati
    return FileResponse(WEB / "privacy.html")


@app.get("/login")
async def login_page():
    return FileResponse(WEB / "login.html")


@app.get('/miniapp')
async def miniapp_page():
    return FileResponse(WEB/'miniapp.html',headers={'Cache-Control':'no-store','Referrer-Policy':'no-referrer'})


def foreign_origin(request: Request) -> bool:
    """Boshqa saytdan kelgan so'rov (CSRF himoyasi). Faqat manzil (host) solishtiriladi: Cloudflare tunnel orqali telefon
    «https://...» dan keladi, server esa o'zini «http://...» deb ko'radi - sxema farqi rad etish sababi emas."""
    origin = request.headers.get('origin')
    if not origin:
        return False
    return urlsplit(origin).netloc.lower() != (request.headers.get('host') or request.base_url.netloc).lower()


# --- Jonli masofaviy boshqaruv (telefondan): faqat Telegram orqali tasdiqlangan ega yoki shu kompyuterning o'zi ---
def remote_allowed(request: Request) -> bool:
    token = request.cookies.get(COOKIE, "")
    return auth.check_token(token) and (token.startswith("tg.") or is_local(request))


@app.get('/remote')
async def remote_page():
    return FileResponse(WEB / 'remote.html', headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})


@app.get('/api/remote/frame')
async def remote_frame(request: Request, w: int = 1280, q: int = 60):
    if not remote_allowed(request):
        return JSONResponse({'error': 'Faqat Telegram orqali (egasi) kiriladi'}, status_code=403)
    from ali import remote_pc
    try:
        data = await asyncio.to_thread(remote_pc.frame, w, q)
    except Exception as e:
        return JSONResponse({'error': f'Ekran olinmadi: {e}'}, status_code=500)
    return Response(data, media_type='image/jpeg', headers={'Cache-Control': 'no-store'})


@app.get('/api/remote/stream')
async def remote_stream(request: Request, w: int = 960, q: int = 45, fps: int = 12):
    """Uzluksiz ekran oqimi: har kadrni alohida so'rash shart emas (tunnel kechikishi har kadrga qo'shilmaydi).
    Format: [4 bayt uzunlik][JPEG]...; ekran o'zgarmasa kadr yuborilmaydi (har 2 s da 0 uzunlikli «tirikman» belgisi)."""
    if not remote_allowed(request):
        return JSONResponse({'error': 'Faqat Telegram orqali (egasi) kiriladi'}, status_code=403)
    import hashlib
    import struct
    from ali import remote_pc
    gap = 1 / max(2, min(int(fps), 20))

    async def frames():
        last, quiet = b"", 0.0
        while not await request.is_disconnected():
            t = asyncio.get_running_loop().time()
            try:
                data = await asyncio.to_thread(remote_pc.frame, w, q)
            except Exception:
                await asyncio.sleep(1)
                continue
            sign = hashlib.md5(data).digest()
            if sign != last:
                last, quiet = sign, t
                yield struct.pack(">I", len(data)) + data
            elif t - quiet > 2:
                quiet = t
                yield struct.pack(">I", 0)
            await asyncio.sleep(max(0.0, gap - (asyncio.get_running_loop().time() - t)))
    # text/event-stream - Cloudflare tunnel bunday javobni bufferlamaydi, kadrlar darhol yetib boradi
    return StreamingResponse(frames(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})


@app.post('/api/remote/input')
async def remote_input(request: Request):
    if not remote_allowed(request):
        return JSONResponse({'error': 'Faqat Telegram orqali (egasi) kiriladi'}, status_code=403)
    if foreign_origin(request):
        return JSONResponse({'error': 'Boshqa manbadan so‘rov rad etildi'}, status_code=403)
    from ali import remote_pc
    body = await json_object(request)
    try:
        return {'ok': True, 'result': await asyncio.to_thread(remote_pc.act, body)}
    except Exception as e:
        return JSONResponse({'ok': False, 'error': str(e)[:300]}, status_code=400)


# --- Telegram akkauntga kirish formasi (terminal o'rniga): telefon -> kod -> parol; egasining o'zi kiritadi ---
@app.get('/tg-login')
async def tg_login_page(request: Request):
    if not is_authed(request.cookies):
        return RedirectResponse('/login')
    return FileResponse(WEB / 'tg-login.html', headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})


@app.post('/api/tg-login/{step}')
async def tg_login_step(step: str, request: Request):
    if not remote_allowed(request):
        return JSONResponse({'error': 'Faqat shu kompyuterdan yoki Telegram orqali (egasi)'}, status_code=403)
    if foreign_origin(request):
        return JSONResponse({'error': 'Boshqa manbadan so‘rov rad etildi'}, status_code=403)
    from ali import tg_login
    fn = {'start': tg_login.start, 'code': tg_login.code, 'password': tg_login.password}.get(step)
    if not fn:
        return JSONResponse({'error': 'Noma’lum qadam'}, status_code=404)
    value = str((await json_object(request)).get('value', ''))[:200]
    return await asyncio.to_thread(fn, value)


@app.post('/api/telegram/login')
async def telegram_login(request: Request):
    if foreign_origin(request):
        return JSONResponse({'ok':False},status_code=403)
    body=await json_object(request)
    if not auth.telegram_owner(body.get('init_data')):
        return JSONResponse({'ok':False,'error':'Mini App faqat Abbos uchun. Botdagi tugmadan qayta oching.'},status_code=403)
    response=JSONResponse({'ok':True,'name':'Abbos'},headers={'Cache-Control':'no-store'})
    # Telegram Desktop/Web Mini App'ni iframe ichida ochadi: u yerda cookie faqat SameSite=None; Secure bilan yuboriladi.
    secure=request.url.scheme=='https' or request.headers.get('x-forwarded-proto')=='https'
    response.set_cookie(COOKIE,auth.telegram_session(),max_age=8*3600,httponly=True,
                        secure=secure,samesite='none' if secure else 'lax')
    return response


@app.post("/api/login")
async def login(request: Request):
    body = await json_object(request)
    if not auth.check_password(body.get("password", "")):
        await asyncio.sleep(1.5)  # parol terishni sekinlashtirish
        return JSONResponse({"ok": False, "locked": auth.locked_for()}, status_code=401)
    response = JSONResponse({"ok": True})
    response.set_cookie(COOKIE, auth.TOKEN, max_age=60 * 60 * 24 * 365, httponly=True,
                        secure=request.url.scheme == "https", samesite="lax")
    return response


@app.get("/manifest.webmanifest")
async def manifest():
    return FileResponse(WEB / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/api/status")
async def status(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    voice = tts.current_voice()
    return {
        "assistant": config.assistant_name,
        "user": config.user_name,
        "models": {
            "claude": config.model,
            "gemini": "ovoz va rasm" if config.gemini_api_key else None,
        },
        "devices": hub.summary(),
        "agents": [a.summary() for a in brain.agents.values()],
        "plugins": plugins.summary(),
        "telegram": bool(hub.listeners),
        "voice": voice.get("name") if voice["provider"] == "elevenlabs" else voice.get("voice"),
        "facts": len(memory.all_facts()),
        "knowledge": len(memory.knowledge_topics()),
        "instagram": list(config.ig_accounts),
        "wake_words": config.wake_words,
        "stt_language": config.stt_language,
        "server_stt": providers.can_transcribe(),
    }


@app.get("/api/monitor")
async def monitor_state(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    snapshot = monitor.snapshot(team())
    snapshot["learning"] = autopilot.learning_status(brain)
    return snapshot


@app.get("/api/agents")
async def agents_list(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    tools = [{"name": "web_search", "description": "Internetdan qidirish", "dangerous": False}] + [
        {"name": s.name, "description": s.description, "dangerous": s.dangerous} for s in brain.registry.values()]
    return {"agents": [a.full() for a in agents.load().values()], "tools": tools}


@app.get("/ig-media/{name}")
async def ig_media(name: str):
    """Instagram joylash uchun vaqtinchalik ochiq rasm (tasodifiy 32 belgili nom, joylangach o'chiriladi)."""
    import re
    from ali.skills.instagram import PUBLIC_MEDIA
    if not re.fullmatch(r"[0-9a-f]{32}\.(jpe?g|png|webp)", name) or not (PUBLIC_MEDIA / name).is_file():
        return JSONResponse({}, status_code=404)
    return FileResponse(PUBLIC_MEDIA / name)


@app.get("/api/outbox/{name}")
async def outbox_file(name: str, request: Request):
    """Agentlar yaratgan Office fayllari (faqat kirgan foydalanuvchiga)."""
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    from ali import outbox
    path = outbox.resolve(name)
    if path is None:
        return JSONResponse({"error": "Fayl topilmadi"}, status_code=404)
    return FileResponse(path, filename=path.name)


@app.get("/api/vault")
async def vault_list(request: Request, q: str = '', folder: str = '', offset: int = 0):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    return memory.vault_list(q[:300], folder, max(0, offset))


@app.get("/api/permissions")
async def permissions_get(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    from ali import permissions
    data = permissions.catalog(brain.registry)
    from ali.connections import catalog
    data['connections'] = catalog(bool(hub.listeners))
    return data


@app.post('/api/connections/{provider}')
async def connection_save(provider: str, request: Request):
    if not is_authed(request.cookies):return JSONResponse({},status_code=401)
    if foreign_origin(request):
        return JSONResponse({'error':'Boshqa manbadan so‘rov rad etildi'},status_code=403)
    from ali.connections import connect
    body=await json_object(request)
    try:return await connect(provider,body.get('token'))
    except ValueError as error:return JSONResponse({'error':str(error)},status_code=400)


@app.post('/api/image-connections/{provider}/{action}')
async def image_connection_action(provider: str, action: str, request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if foreign_origin(request):
        return JSONResponse({'error': 'Boshqa manbadan so‘rov rad etildi'}, status_code=403)
    from ali import image_connections
    if provider not in image_connections.FIELDS or action not in ('configure', 'test'):
        return JSONResponse({'error': 'Noma’lum rasm amali'}, status_code=400)
    try:
        if action == 'configure':
            return await image_connections.configure(provider, await json_object(request))
        result = await asyncio.to_thread(image_connections.test_image, provider)
        return JSONResponse(result, status_code=200 if result['ok'] else 400)
    except ValueError as error:
        return JSONResponse({'error': str(error)}, status_code=400)
    except OSError:
        return JSONResponse({'error': 'Rasm sozlamasi yoki natijasini saqlab bo‘lmadi'}, status_code=500)


@app.post('/api/creative-video')
async def creative_video_start(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if foreign_origin(request):
        return JSONResponse({'error': 'Boshqa manbadan so‘rov rad etildi'}, status_code=403)
    from ali import creative_video
    body = await json_object(request)
    try:
        job_id = creative_video.create(str(body.get('idea', '')), str(body.get('style', '2D serial')),
                                       str(body.get('format', '9:16')), review=True)
        return {'id': job_id}
    except ValueError as error:
        return JSONResponse({'error': str(error)}, status_code=400)


@app.get('/api/creative-video/{job_id}')
async def creative_video_status(job_id: str, request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if not re.fullmatch(r'[0-9a-f]{32}', job_id):
        return JSONResponse({}, status_code=404)
    from ali import creative_video
    item = creative_video.get(job_id)
    return item if item else JSONResponse({}, status_code=404)


@app.get('/api/creative-video/{job_id}/character')
async def creative_video_character(job_id: str, request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if not re.fullmatch(r'[0-9a-f]{32}', job_id):
        return JSONResponse({}, status_code=404)
    from ali import creative_video
    path = creative_video.character_path(job_id)
    return FileResponse(path) if path else JSONResponse({}, status_code=404)


@app.get('/api/creative-voices')
async def creative_voices(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    from ali import studio_voice
    return {'voices': studio_voice.options()}


@app.get('/api/creative-latest')
async def creative_latest(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    paths = [p for p in (config.data_dir / 'creative_videos').glob('*/job.json')
             if re.fullmatch(r'[0-9a-f]{32}', p.parent.name)]
    latest = max(paths, key=lambda p: p.stat().st_mtime) if paths else None
    return {'id': latest.parent.name if latest else None}


@app.get('/api/creative-history')
async def creative_history(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    from ali import creative_video
    return {'items': creative_video.history()}


@app.get('/api/youtube/status')
async def youtube_status(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    from ali import youtube_account
    return youtube_account.status()


@app.post('/api/youtube/{action}')
async def youtube_action(action: str, request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if foreign_origin(request):
        return JSONResponse({}, status_code=403)
    from ali import youtube_account
    try:
        if action == 'connect':
            return youtube_account.begin()
        if action == 'configure':
            body = await json_object(request)
            return youtube_account.configure(body)
        return JSONResponse({}, status_code=404)
    except ValueError as error:
        return JSONResponse({'error':str(error)}, status_code=400)


@app.get('/api/youtube/callback')
async def youtube_callback(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({'error':'Avval localhost:8000 orqali Ali tizimiga kiring'}, status_code=401)
    from ali import youtube_account
    try:
        await asyncio.to_thread(youtube_account.finish, request.query_params.get('state', ''), request.query_params.get('code', ''))
        return RedirectResponse('/#video')
    except (ValueError, httpx.HTTPError) as error:
        return JSONResponse({'error':str(error) if isinstance(error, ValueError) else 'Google bilan ulanish bajarilmadi'}, status_code=400)


@app.get('/api/creative-video/{job_id}/scene/{index}')
async def creative_scene(job_id: str, index: int, request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    from ali import creative_video
    path = creative_video.scene_path(job_id, index)
    return FileResponse(path) if path else JSONResponse({}, status_code=404)


@app.post('/api/creative-video/{job_id}/{action}')
async def creative_action(job_id: str, action: str, request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if foreign_origin(request):
        return JSONResponse({}, status_code=403)
    from ali import creative_video, studio_voice
    job = creative_video.get(job_id)
    if not job:
        return JSONResponse({}, status_code=404)
    try:
        if action == 'telegram':
            return {'message': await creative_video.send_telegram(job_id)}
        if action == 'youtube':
            from ali import youtube_account
            return await asyncio.to_thread(youtube_account.upload, job_id)
        if action == 'aistudio':
            from ali import studio_audio
            return studio_audio.use_aistudio(job_id)
        body = await json_object(request)
        if action == 'render':
            creative_video.start_render(job_id, body.get('voices', {}))
            return {'message': 'Video yig‘ish boshlandi'}
        if action == 'continue':
            return {'id': creative_video.continue_episode(job_id, str(body.get('direction', '')))}
        if action == 'preview':
            if job.get('status') != 'ready':
                raise ValueError('Avval sahnalar tayyor bo‘lishini kuting')
            speaker = str(body.get('speaker', 'Hikoyachi'))
            scene = next((s for s in job['story']['scenes'] if (s.get('speaker') or 'Hikoyachi') == speaker), None)
            if not scene:
                raise ValueError('Qahramon topilmadi')
            if body.get('voice') == 'aistudio':
                from ali import studio_audio
                path = studio_audio.path(job_id, job['story']['scenes'].index(scene)+1)
                if path is None:
                    raise ValueError('Shu sahnaning AI Studio WAV faylini yuklang')
                return FileResponse(path, media_type='audio/wav')
            data = await studio_voice.speak(str(scene['voice'])[:200], str(body.get('voice', 'expressive')), scene.get('emotion', 'neutral'))
            return Response(data, media_type='audio/mpeg', headers={'Cache-Control': 'no-store'})
        return JSONResponse({}, status_code=404)
    except (ValueError, RuntimeError) as error:
        return JSONResponse({'error': str(error)}, status_code=400)


@app.post('/api/creative-video/{job_id}/audio/{index}')
async def creative_audio_upload(job_id: str, index: int, request: Request, file: UploadFile = File(...)):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if foreign_origin(request):
        return JSONResponse({}, status_code=403)
    from ali import studio_audio
    try:
        data = await file.read(studio_audio.MAX_BYTES + 1)
        return await asyncio.to_thread(studio_audio.save, job_id, index, data)
    except ValueError as error:
        return JSONResponse({'error': str(error)}, status_code=400)
    finally:
        await file.close()


@app.get('/api/creative-video/{job_id}/audio/{index}')
async def creative_audio_file(job_id: str, index: int, request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    from ali import studio_audio
    path = studio_audio.path(job_id, index)
    return FileResponse(path, media_type='audio/wav') if path else JSONResponse({}, status_code=404)


def is_local(request: Request) -> bool:
    """So'rov aynan shu kompyuterdan (localhost) - tunnel/proxy orqali emas."""
    host = (request.headers.get("host") or "").split(":")[0]
    proxied = any(h in request.headers for h in ("x-forwarded-for", "cf-connecting-ip", "x-real-ip"))
    return (request.client is not None and request.client.host in ("127.0.0.1", "::1")
            and host in ("localhost", "127.0.0.1", "[::1]") and not proxied)


@app.get("/api/local-access")
async def local_access_get(request: Request):
    """Kompyuterdagi AI ilovalari (Claude, ChatGPT, Gemini) - ruxsat holati. Faqat localhost'da so'raladi."""
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    from ali import local_ai
    return {**local_ai.summary(), "local": is_local(request), "facts": len(memory.all_facts())}


@app.post("/api/local-access")
async def local_access_save(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if not is_local(request):
        return JSONResponse({"error": "Ruxsat faqat shu kompyuterning o'zidan beriladi"}, status_code=403)
    if foreign_origin(request):
        return JSONResponse({'error': 'Boshqa manbadan so‘rov rad etildi'}, status_code=403)
    body = await json_object(request)
    if not isinstance(body.get("allowed"), bool):
        return JSONResponse({"error": "allowed: true/false"}, status_code=400)
    from ali import local_ai
    local_ai.set_access(body["allowed"])
    return local_ai.summary()


@app.get("/api/mcp/{key}/start")
async def mcp_start(key: str, request: Request):
    """Tashqi MCP (ChatPlace) - brauzerda kirish sahifasiga yo'naltiradi (OAuth)."""
    if not is_authed(request.cookies):
        return RedirectResponse("/login")
    from ali import mcp_client
    if key not in mcp_client.SERVERS:
        return JSONResponse({"error": "Noma'lum xizmat"}, status_code=404)
    redirect = str(request.base_url).rstrip("/") + f"/api/mcp/{key}/callback"
    try:
        url = await asyncio.to_thread(mcp_client.start_auth, key, redirect)
    except Exception as e:
        return HTMLResponse(f"<h3>Ulanib bo'lmadi: {html.escape(str(e))[:300]}</h3>", status_code=502)
    return RedirectResponse(url)


@app.get("/api/mcp/{key}/callback")
async def mcp_callback(key: str, request: Request, code: str = "", state: str = "", error: str = ""):
    from ali import mcp_client
    if error or not code:
        return HTMLResponse(f"<h3>Ruxsat berilmadi: {html.escape(error or 'kod yo‘q')}</h3>", status_code=400)
    try:
        name = await asyncio.to_thread(mcp_client.finish_auth, state, code)
        tools = await asyncio.to_thread(mcp_client.list_tools, key)
    except Exception as e:
        return HTMLResponse(f"<h3>Ulanib bo'lmadi: {html.escape(str(e))[:300]}</h3>", status_code=400)
    return HTMLResponse(f"<meta charset='utf-8'><body style='font-family:sans-serif;padding:40px'><h2>✅ {name} Ali'ga ulandi</h2>"
                        f"<p>{len(tools)} ta vosita mavjud. Bu oynani yopishingiz mumkin.</p></body>")


@app.get("/api/dashboard")
async def dashboard_data(request: Request, refresh: int = 0):
    """Asosiy ekran: ob-havo, kripto, aksiya/fyuchers, yangiliklar (10 daqiqa kesh)."""
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    from ali import dashboard
    return await asyncio.to_thread(dashboard.get, bool(refresh))


@app.get("/api/memory-info")
async def memory_info(request: Request):
    """Ali xotirasi qayerda va nimalar saqlangan - egasi aniq bilib tursin."""
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    from ali import agents as agents_mod
    from ali.agents import split_lessons
    from ali import obsidian
    from ali.memory import JOURNAL_DIR
    team = []
    for a in agents_mod.load().values():
        _, lessons = split_lessons(a.prompt)
        team.append({"key": a.key, "name": a.name, "icon": a.icon, "lessons": len(lessons), "learn": len(a.learn),
                     "knowledge": memory.agent_knowledge_summary(a.key)["count"]})
    return {**memory.stats(), "db": str(config.db_path.resolve()), "journal": str(JOURNAL_DIR.resolve()),
            "agents_dir": str(agents_mod.AGENTS_DIR.resolve()), "team": team, "local": is_local(request),
            "obsidian": str(obsidian.root() or ""), "obsidian_uri": obsidian.open_uri()}


@app.post("/api/memory-open")
async def memory_open(request: Request):
    """Xotira papkasini shu kompyuterda Explorer'da ochadi (faqat localhost)."""
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if not is_local(request):
        return JSONResponse({"error": "Faqat shu kompyuterdan"}, status_code=403)
    import os
    from ali.memory import JOURNAL_DIR
    JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
    os.startfile(str(JOURNAL_DIR.resolve()))
    return {"ok": True}


MEMORY_SOURCES = {"codex": "ChatGPT", "claude": "Claude", "gemini": "Gemini", "other": "Boshqa"}


@app.post("/api/memory-import")
async def memory_import(request: Request):
    """ChatGPT / Claude / Gemini'dagi saqlangan xotiralarni Ali xotirasiga qo'shadi (egasi nusxalab joylaydi)."""
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if foreign_origin(request):
        return JSONResponse({'error': 'Boshqa manbadan so‘rov rad etildi'}, status_code=403)
    import hashlib
    import re
    body = await json_object(request)
    source = MEMORY_SOURCES.get(str(body.get("source")), "Boshqa")
    text = str(body.get("text") or "")[:20000]
    lines = [re.sub(r"^\s*(?:[-*•·]|\d+[.)])\s*", "", line).strip() for line in text.splitlines()]
    lines = [l for l in lines if len(l) >= 3][:150]
    if not lines:
        return JSONResponse({"error": "Xotira matni bo‘sh"}, status_code=400)
    known = set(memory.all_facts().values())
    added = 0
    for line in lines:
        if line[:500] in known:
            continue
        memory.set_fact(f"{source} xotirasi {hashlib.sha1(line.encode()).hexdigest()[:6]}", line[:500])
        added += 1
    memory.add_knowledge(f"[xotira] {source} saqlangan xotiralari", "\n".join(f"- {l}" for l in lines))
    from ali.evolution import refresh_ali
    refresh_ali(brain)  # yangi faktlar Ali ko'rsatmasiga darhol kirsin
    return {"message": f"{source}: {added} ta yangi xotira qo‘shildi ({len(lines) - added} tasi allaqachon bor edi)",
            "facts": len(memory.all_facts())}


@app.post("/api/ai-apps/{key}/{action}")
async def ai_app_action(key: str, action: str, request: Request):
    """AI ilovasini API'siz ulash: o'rnatish, kirish oynasini ochish, tekshirish (eslab qolinadi), unutish.
    Faqat shu kompyuterdan - ilova shu kompyuterda ishlaydi."""
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if not is_local(request):
        return JSONResponse({"error": "Ilovalarni faqat shu kompyuterning o'zidan ulash mumkin"}, status_code=403)
    if foreign_origin(request):
        return JSONResponse({'error': 'Boshqa manbadan so‘rov rad etildi'}, status_code=403)
    from ali import local_ai
    if key == "_coach" and action == "learn":  # hozir: barcha agentlarni Pro AI'lardan o'qitish (fonda)
        if not local_ai.connected():
            return JSONResponse({"error": "Avval kamida bitta AI ilovani ulang va tekshiring"}, status_code=400)
        from ali import autopilot
        asyncio.get_running_loop().run_in_executor(None, autopilot.pro_learn_all, brain)
        return {"message": f"Murabbiy {len(brain.agents)} ta agentni {', '.join(local_ai.NAMES[k] for k in local_ai.connected())} "
                           "orqali o'qitishni boshladi. Jarayon Monitoring’da, tugagach xabar keladi.", **local_ai.summary()}
    if key == "_coach" and action in {"on", "off"}:  # Murabbiy Pro ilova orqali o'qitsin
        local_ai.set_option("_coach", action == "on")
        return {"message": "Murabbiy Pro orqali o'qitadi" if action == "on" else "Murabbiy oddiy rejimda", **local_ai.summary()}
    if key in local_ai.PROGRAMS and action == "open":
        try:
            await asyncio.to_thread(local_ai.open_program, key)
        except RuntimeError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return {"message": f"{local_ai.PROGRAMS[key][0]} ochildi", **local_ai.summary()}
    if key in local_ai.SERVICES and action in {"install", "login", "verify", "forget"}:  # GitHub, Vercel ilovalari
        try:
            if action == "install":
                message = await asyncio.to_thread(local_ai.install_service, key)
            elif action == "login":
                await asyncio.to_thread(local_ai.login_service, key)
                message = "Oyna ochildi - brauzerda akkauntingizga kiring, keyin “Tekshirish” ni bosing."
            elif action == "verify":
                ok, message = await asyncio.to_thread(local_ai.verify_service, key)
                if not ok:
                    return JSONResponse({"error": message, **local_ai.summary()}, status_code=400)
            else:
                local_ai.remember(key, None)
                message = "Ulanish unutildi"
        except RuntimeError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return {"message": message, **local_ai.summary()}
    if key not in local_ai.PACKAGES or action not in {"install", "login", "verify", "forget", "primary", "unprimary"}:
        return JSONResponse({"error": "Noma'lum ilova yoki amal"}, status_code=400)
    try:
        if action in {"primary", "unprimary"}:
            if action == "primary" and key not in local_ai.connected():
                return JSONResponse({"error": "Avval ilovani ulang va tekshiring"}, status_code=400)
            local_ai.set_option("_primary", key if action == "primary" else None)
            message = (f"{local_ai.NAMES[key]} Pro endi Ali'ning asosiy miyasi (shu kompyuterdan)" if action == "primary"
                       else "Asosiy miya: Claude API")
        elif action == "install":
            message = await asyncio.to_thread(local_ai.install, key)
        elif action == "login":
            await asyncio.to_thread(local_ai.open_login, key)
            message = "Kompyuterda oyna ochildi - akkauntingizga kiring, keyin “Tekshirish” ni bosing."
        elif action == "verify":
            ok, message = await asyncio.to_thread(local_ai.verify, key)
            if ok:
                local_ai.set_access(True)  # egasi shu kompyuterdan o'zi uladi - foydalanishga ruxsat
            else:
                return JSONResponse({"error": message, **local_ai.summary()}, status_code=400)
        else:
            local_ai.remember(key, None)
            if local_ai.option("_primary") == key:
                local_ai.set_option("_primary", None)
            message = "Ulanish unutildi"
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"message": message, **local_ai.summary()}


@app.post("/api/permissions/preset/{name}")
async def permissions_preset(name: str, request: Request):
    """Tayyor rejim: computer - kompyuterdagi ishlar so'ramasdan, tashqi amallar tasdiq bilan; safe - hammasi tasdiq bilan.
    Faqat shu kompyuterdan."""
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if not is_local(request):
        return JSONResponse({"error": "Rejimni faqat shu kompyuterdan o'zgartirish mumkin"}, status_code=403)
    if foreign_origin(request):
        return JSONResponse({'error': 'Boshqa manbadan so‘rov rad etildi'}, status_code=403)
    from ali import permissions
    try:
        permissions.apply_preset(name, brain.registry)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"ok": True}


@app.post("/api/permissions")
async def permissions_save(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if foreign_origin(request):
        return JSONResponse({'error':'Boshqa manbadan so‘rov rad etildi'}, status_code=403)
    from ali import permissions
    body = await json_object(request)
    try:
        permissions.save(body.get('rules') if isinstance(body, dict) else None, brain.registry)
    except (ValueError, TypeError):
        return JSONResponse({'error':'Ruxsatlar formati noto‘g‘ri'}, status_code=400)
    return {'ok':True}


@app.get("/api/vault/entry")
async def vault_entry(request: Request, id: str):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    row = memory.vault_detail(id)
    return row if row else JSONResponse({"error": "Yozuv topilmadi"}, status_code=404)


@app.post("/api/vault")
async def vault_save(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    body = await json_object(request)
    title, content = body.get('title'), body.get('content')
    if not isinstance(title, str) or not isinstance(content, str) or not title.strip() or not content.strip() or len(title)>200 or len(content)>20000:
        return JSONResponse({"error": "Sarlavha va matnni tekshiring (200 / 20000 belgi)."}, status_code=400)
    return {"id": memory.add_vault_note(title, content)}


@app.post("/api/agents")
async def agents_save(request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    b = await json_object(request)
    if not isinstance(b.get('tools', []), list) or not isinstance(b.get('learn', []), list):
        return JSONResponse({'error': 'Vositalar va mavzular ro‘yxat bo‘lishi kerak'}, status_code=400)
    try:
        a = agents.save(str(b.get("key", "")), str(b.get("name", "")), str(b.get("icon", "")),
                        str(b.get("description", "")), [str(t) for t in b.get("tools") or [] if str(t) in brain.registry or t == "web_search"],
                        str(b.get("prompt", "")), [str(t) for t in b.get("learn") or []])
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"ok": True, "agent": a.full()}


@app.delete("/api/agents/{key}")
async def agents_delete(key: str, request: Request):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    try:
        return {"ok": agents.delete(key)}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/api/tts")
async def speak(request: Request):
    if not is_authed(request.cookies):
        return Response(status_code=401)
    body = await json_object(request)
    if not isinstance(body.get('text', ''), str):
        return JSONResponse({'error': 'Matn satr bo‘lishi kerak'}, status_code=400)
    audio = await tts.synthesize(body.get("text", ""))
    return Response(audio, media_type="audio/mpeg") if audio else Response(status_code=204)


@app.post("/api/transcribe")
async def transcribe(request: Request, file: UploadFile = File(...)):
    if not is_authed(request.cookies):
        return JSONResponse({}, status_code=401)
    if not providers.can_transcribe():
        return JSONResponse({"error": "GEMINI_API_KEY yo'q"}, status_code=400)
    data = await file.read()
    text = await asyncio.to_thread(providers.transcribe, data, file.filename or "audio.webm")
    return {"text": text}


# --- Jonli aloqa ---
@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if not is_authed(ws.cookies):
        await ws.close(code=4401)
        return
    await ws.accept()
    device = hub.add(ws, ws.query_params.get("device", "desktop"))
    await ws.send_json({"type": "hello", "device_id": device.id})
    await ws.send_json({"type": "history", "messages": memory.recent_messages(brain.session_id)})
    hub.broadcast({"type": "devices", "devices": hub.summary()})
    try:
        while True:
            msg = await ws.receive_json()
            kind = msg.get("type")
            if kind == "ask":
                asyncio.create_task(handle_ask(device.id, msg, allow_local=is_local(ws)))
            elif kind == "confirm":
                hub.resolve_confirm(msg.get("id", ""), bool(msg.get("ok")))
            elif kind == "location":
                hub.set_location(device.id, {
                    "lat": msg["lat"], "lon": msg["lon"], "accuracy": msg.get("accuracy"),
                    "device": device.kind, "time": time.strftime("%H:%M:%S"),
                })
            elif kind == "new_session":
                if brain.lock.locked():
                    await ws.send_json({"type": "busy"})
                    continue
                brain.new_session()
                hub.broadcast({"type": "session_reset"})
    except WebSocketDisconnect:
        pass
    finally:
        hub.remove(device.id)
        hub.broadcast({"type": "devices", "devices": hub.summary()})


async def handle_ask(device_id: str, msg: dict, allow_local: bool = False):
    text = str(msg.get("text", "")).strip()
    images = msg.get("images") or None
    if not text and not images:
        return
    if brain.lock.locked():
        hub.broadcast({"type": "busy"})
        return
    try:
        await run_ask(text, images, bool(msg.get("deep")), bool(msg.get("super")),
                      source=device_id, req_id=msg.get("id"), agent=str(msg.get("agent") or "") or None, allow_local=allow_local,
                      direct=(str(msg.get("ai") or "") if str(msg.get("ai") or "") in {"claude", "codex", "bedrock"} else None))
    except AskError:
        pass  # xato allaqachon ekranlarga yuborilgan


def lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


if __name__ == "__main__":
    with socket.socket() as probe:  # port band: Ali'ning o'zi bo'lsa - jim chiqamiz; boshqa dastur bo'lsa - qayta urinamiz
        if probe.connect_ex(("127.0.0.1", config.port)) == 0:
            import httpx
            try:
                ours = httpx.get(f"http://127.0.0.1:{config.port}/healthz", timeout=5).json() == {"ok": True}
            except (httpx.HTTPError, ValueError):
                ours = False
            if ours:
                print(f"  Port {config.port} band - {config.assistant_name} allaqachon ishlayapti: http://localhost:{config.port}")
                raise SystemExit(0)
            msg = f"Port {config.port} ni boshqa dastur egallagan - {config.assistant_name} ishga tusha olmadi, qayta uriniladi"
            print("  " + msg)
            log.error(msg)
            raise SystemExit(3)  # autostart.cmd 10 soniyadan keyin qayta urinadi
    print(f"\n  {config.assistant_name} serveri ishga tushdi")
    print(f"  Kompyuter:   http://localhost:{config.port}")
    print(f"  Wi-Fi:       http://{lan_ip()}:{config.port}   (mikrofon faqat HTTPS da ishlaydi -> tunnel.bat)")
    if not config.access_password:
        print(f"  Parol:       {auth.PASSWORD}   (data/password.txt; .env da ACCESS_PASSWORD bilan o'zgartiring)")
    uvicorn.run(app, host=config.host, port=config.port, log_level="warning")
