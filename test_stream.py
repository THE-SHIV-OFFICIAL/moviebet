"""Stream / watch-page / sound-fix tests with a fake Telegram (no network, no bot token needed).

Run:  python3 test_stream.py
The real web routes and the real ffmpeg run against a small video that is generated on the spot, and a fake
media session hands out its bytes exactly the way Telegram does (and refuses requests Telegram would refuse).
Needs: aiohttp, pyrofork, jinja2. The ffmpeg tests are skipped when ffmpeg is not available.
"""
import asyncio, hashlib, json, os, random, socket, subprocess, sys, tempfile, types, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)


def _free_port():
    s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close(); return port


PORT = _free_port()
os.environ.update({'API_ID': '1', 'API_HASH': 'x', 'BOT_TOKEN': '1:x', 'DATABASE_URI': 'mongodb://x', 'PAYMENT_API_KEY': 'k',
                   'PORT': str(PORT), 'LOG_CHANNEL': '-1001234567890', 'FQDN': f'127.0.0.1:{PORT}', 'HAS_SSL': 'False',
                   'NO_PORT': 'True', 'AAC_IDLE_TIMEOUT': '30'})

from util.stream_plan import plan_chunks, parse_range, MAX_CHUNK   # noqa: E402
from util import media_probe                                       # noqa: E402

MB = 1024 * 1024


class PlanTests(unittest.TestCase):
    def test_pieces_follow_telegram_rules_and_cover_the_range(self):
        rnd = random.Random(7)
        cases = [(0, 0), (0, 5 * MB), (1, 1), (MB, MB), (MB - 1, MB), (3 * MB + 77, 9 * MB + 5), (131071, 131073)]
        cases += [(a, a + rnd.randint(0, 6 * MB)) for a in (rnd.randint(0, 50 * MB) for _ in range(200))]
        for start, end in cases:
            pieces = list(plan_chunks(start, end))
            self.assertLessEqual(pieces[0][0], start)
            self.assertLessEqual(pieces[0][1], 128 * 1024, 'first piece must be small (fast start)')
            pos = pieces[0][0]
            for off, limit in pieces:
                self.assertEqual(off, pos, 'pieces must follow each other without holes')
                self.assertEqual(off % 4096, 0); self.assertEqual(limit % 4096, 0); self.assertEqual(MAX_CHUNK % limit, 0)
                self.assertEqual(off // MB, (off + limit - 1) // MB, 'a piece may not cross a 1 MB border')
                pos += limit
            self.assertGreater(pos, end)
            self.assertLessEqual(pieces[-1][0], end)

    def test_big_range_uses_full_size_pieces(self):
        pieces = list(plan_chunks(0, 20 * MB - 1))
        self.assertEqual([p[1] for p in pieces[:4]], [131072, 131072, 262144, 524288])
        self.assertTrue(all(p[1] == MB for p in pieces[4:]))

    def test_range_header(self):
        self.assertEqual(parse_range('', 1000), (0, 999))
        self.assertEqual(parse_range('bytes=0-', 1000), (0, 999))
        self.assertEqual(parse_range('bytes=10-19', 1000), (10, 19))
        self.assertEqual(parse_range('bytes=990-5000', 1000), (990, 999))
        self.assertEqual(parse_range('bytes=-100', 1000), (900, 999))        # last 100 bytes (used to crash)
        self.assertEqual(parse_range('bytes=0-0', 1000), (0, 0))
        for bad in ('bytes=1000-', 'bytes=5-2', 'bytes=abc-', 'items=0-5', 'bytes=-0'):
            self.assertIsNone(parse_range(bad, 1000), bad)


FFMPEG_TEXT = """Input #0, matroska,webm, from 'x.mkv':
  Duration: 00:24:02.50, start: 0.000000, bitrate: 2500 kb/s
  Stream #0:0(jpn): Video: hevc (Main 10), yuv420p10le(tv, bt709), 1920x1080 [SAR 1:1 DAR 16:9], 23.98 fps (default)
  Stream #0:1(hin): Audio: eac3, 48000 Hz, 5.1(side), fltp, 640 kb/s (default)
    Metadata:
      title           : Hindi DDP 5.1
  Stream #0:2(jpn): Audio: aac (LC), 48000 Hz, stereo, fltp
  Stream #0:3(eng): Subtitle: ass
  Stream #0:4: Video: mjpeg, yuvj420p, 600x900, 90k tbr (attached pic)
"""


class ProbeParseTests(unittest.TestCase):
    def test_tracks(self):
        info = media_probe.parse_ffmpeg_info(FFMPEG_TEXT)
        self.assertEqual(info['duration'], 1442.5)
        self.assertEqual(info['video'], {'codec': 'hevc', 'width': 1920, 'height': 1080})
        self.assertEqual([(a['codec'], a['language'], a['browser_ok']) for a in info['audio']],
                         [('eac3', 'Hindi', False), ('aac', 'Japanese', True)])
        self.assertEqual(info['audio'][0]['label'], 'Hindi (DDP 5.1)')
        self.assertTrue(media_probe.needs_sound_fix(info))

    def test_playable_audio_needs_no_fix(self):
        info = media_probe.parse_ffmpeg_info(FFMPEG_TEXT.replace('eac3', 'aac'))
        self.assertFalse(media_probe.needs_sound_fix(info))
        self.assertFalse(media_probe.needs_sound_fix(media_probe.parse_ffmpeg_info('')))

    def test_hevc_gets_the_tag_iphones_need(self):
        self.assertIn('hvc1', media_probe.build_aac_cmd('u', video_codec='hevc'))
        self.assertNotIn('hvc1', media_probe.build_aac_cmd('u', video_codec='h264'))


# ------------------------------------------------------------------ fake Telegram
try:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer   # noqa: F401
    from pyrogram import raw
    from pyrogram.file_id import FileType
    from pyrogram.errors import FileReferenceExpired
    HAVE_STACK = True
except Exception as e:      # pragma: no cover
    HAVE_STACK, _WHY = False, repr(e)

FFMPEG = media_probe.ffmpeg_path()


class FakeSession:
    """Answers upload.GetFile like Telegram and refuses what Telegram refuses."""
    def __init__(self, data):
        self.data, self.calls, self.fail_next, self.active, self.peak = data, [], [], 0, 0

    async def send(self, query, *a, **k):
        off, limit = query.offset, query.limit
        assert off % 4096 == 0 and limit % 4096 == 0 and MB % limit == 0, ('LIMIT_INVALID', off, limit)
        assert off // MB == (off + limit - 1) // MB, ('crosses 1MB', off, limit)
        self.calls.append((off, limit))
        self.active += 1; self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0.002)
            if self.fail_next:
                raise self.fail_next.pop(0)
            return raw.types.upload.File(type=raw.types.storage.FileMp4(), mtime=0, bytes=self.data[off:off + limit])
        finally:
            self.active -= 1


def _make_video(path):
    cmd = [FFMPEG, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
           '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=24', '-f', 'lavfi', '-i', 'sine=frequency=440',
           '-f', 'lavfi', '-i', 'sine=frequency=880', '-t', '12', '-map', '0:v', '-map', '1:a', '-map', '2:a',
           '-c:v', 'libx264', '-preset', 'ultrafast', '-b:v', '3500k', '-g', '24', '-pix_fmt', 'yuv420p',
           '-c:a:0', 'eac3', '-ac:a:0', '6', '-b:a:0', '384k', '-c:a:1', 'aac', '-ac:a:1', '2',
           '-metadata:s:a:0', 'language=hin', '-metadata:s:a:0', 'title=Hindi DDP 5.1', '-metadata:s:a:1', 'language=eng',
           path]
    subprocess.run(cmd, check=True)


def _streams(data):
    """codec list of a media blob, read back with ffmpeg."""
    with tempfile.NamedTemporaryFile(suffix='.mp4', delete=False) as f:
        f.write(data); name = f.name
    try:
        err = subprocess.run([FFMPEG, '-hide_banner', '-i', name], capture_output=True, text=True).stderr
        dec = subprocess.run([FFMPEG, '-hide_banner', '-v', 'error', '-i', name, '-f', 'null', '-'], capture_output=True, text=True)
        return media_probe.parse_ffmpeg_info(err), err, dec.stderr
    finally:
        os.unlink(name)


@unittest.skipUnless(HAVE_STACK, 'aiohttp / pyrofork not installed')
class StreamTests(unittest.IsolatedAsyncioTestCase):
    NAME = 'Demon.Slayer.S03E07.1080p.Hindi.DDP5.1 [टेस्ट].mkv'
    MSG, UNIQUE = 4242, 'AgADabcdef'

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.path = os.path.join(cls.tmp, 'sample.mkv')
        if FFMPEG:
            _make_video(cls.path)
            cls.data = open(cls.path, 'rb').read()
        else:
            cls.data = random.Random(1).randbytes(5 * MB + 12345)

    async def asyncSetUp(self):
        import util.file_properties as fp, util.custom_dl as dl, util.render_template as rt
        from plugins import route
        from ftmbotzx_botz import multi_clients, work_loads, FtmbotzxBot
        self.route, self.fp, self.work_loads = route, fp, work_loads
        multi_clients[0] = FtmbotzxBot; work_loads[0] = 0
        fp._file_cache.clear(); route.class_cache.clear(); media_probe._cache.clear(); route._AAC_SEM = None
        self.session = FakeSession(self.data)
        self.lookups = 0
        test = self

        async def fake_get_file_ids(client, chat_id, id):
            test.lookups += 1
            if int(id) != test.MSG:
                raise route.FIleNotFound
            return types.SimpleNamespace(dc_id=4, file_size=len(test.data), mime_type='video/x-matroska', file_name=test.NAME,
                                         unique_id=test.UNIQUE, file_type=FileType.DOCUMENT, media_id=1, access_hash=2,
                                         file_reference=b'ref%d' % test.lookups, thumbnail_size='')

        async def fake_media_session(self_, client, file_id):
            return test.session

        async def no_poster(*a):
            return {}

        async def no_clear(msg_id):
            test.cleared = msg_id
        self.cleared = None
        self._old = (fp.get_file_ids, dl.get_file_ids, dl.ByteStreamer.generate_media_session, rt._poster_meta, route._forget_stream)
        fp.get_file_ids = dl.get_file_ids = fake_get_file_ids
        dl.ByteStreamer.generate_media_session = fake_media_session
        rt._poster_meta = no_poster
        route._forget_stream = no_clear
        app = web.Application(); app.add_routes(route.routes)
        self.runner = web.AppRunner(app); await self.runner.setup()
        await web.TCPSite(self.runner, '127.0.0.1', PORT).start()
        import aiohttp
        self.http = aiohttp.ClientSession()
        self.base = f'http://127.0.0.1:{PORT}'
        self.q = f'?hash={self.UNIQUE[:6]}'

    async def asyncTearDown(self):
        import util.file_properties as fp, util.custom_dl as dl, util.render_template as rt
        fp.get_file_ids, dl.get_file_ids, dl.ByteStreamer.generate_media_session, rt._poster_meta, self.route._forget_stream = self._old
        await self.http.close(); await self.runner.cleanup()

    async def get(self, path, **headers):
        async with self.http.get(self.base + path, headers=headers) as r:
            return r.status, dict(r.headers), await r.read()

    async def test_whole_file_is_byte_exact_and_fetched_ahead(self):
        status, headers, body = await self.get(f'/{self.MSG}/x.mkv{self.q}')
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.md5(body).hexdigest(), hashlib.md5(self.data).hexdigest())
        self.assertEqual(int(headers['Content-Length']), len(self.data))
        self.assertEqual(self.session.calls[0], (0, 131072), 'first request must be the small fast-start piece')
        self.assertGreaterEqual(self.session.peak, 2, 'next pieces must be requested ahead')
        self.assertEqual(self.work_loads[0], 0)

    async def test_ranges_are_byte_exact(self):
        size, rnd = len(self.data), random.Random(3)
        ranges = [(0, 0), (0, 1), (MB, MB), (MB - 1, MB), (size - 1, size - 1), (size - 5000, size - 1), (1048576, 2097152)]
        ranges += [(a, min(size - 1, a + rnd.randint(0, 2 * MB))) for a in (rnd.randint(0, size - 1) for _ in range(25))]
        for a, b in ranges:
            status, headers, body = await self.get(f'/{self.MSG}/x.mkv{self.q}', Range=f'bytes={a}-{b}')
            self.assertEqual(status, 206, (a, b))
            self.assertEqual(headers['Content-Range'], f'bytes {a}-{b}/{size}')
            self.assertEqual(body, self.data[a:b + 1], (a, b))
        status, headers, body = await self.get(f'/{self.MSG}/x.mkv{self.q}', Range='bytes=-777')
        self.assertEqual((status, body), (206, self.data[-777:]))
        status, _, _ = await self.get(f'/{self.MSG}/x.mkv{self.q}', Range=f'bytes={size}-')
        self.assertEqual(status, 416)

    async def test_network_hiccup_and_expired_reference_do_not_cut_the_video(self):
        self.session.fail_next = [TimeoutError(), FileReferenceExpired(), OSError('reset')]
        status, _, body = await self.get(f'/{self.MSG}/x.mkv{self.q}')
        self.assertEqual(status, 200)
        self.assertEqual(body, self.data)
        self.assertGreaterEqual(self.lookups, 2, 'an expired reference must be refreshed from the message')

    async def test_bad_links(self):
        self.assertEqual((await self.get(f'/{self.MSG}/x.mkv?hash=zzzzzz'))[0], 403)
        self.assertEqual((await self.get(f'/999/x.mkv{self.q}'))[0], 404)
        self.assertEqual(self.cleared, 999, 'a deleted stream copy must be forgotten so the API makes a new link')
        for junk in ('/favicon.ico', '/robots.txt', '/wp-login.php', '/watch/js/wow.min.js'):
            self.assertEqual((await self.get(junk))[0], 404, junk)

    async def test_head_and_non_english_file_name(self):
        async with self.http.head(f'{self.base}/{self.MSG}/x.mkv{self.q}') as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(int(r.headers['Content-Length']), len(self.data))
            self.assertIn("filename*=UTF-8''", r.headers['Content-Disposition'])
        self.assertEqual(self.session.calls, [], 'HEAD must not download anything from Telegram')

    async def test_watch_page(self):
        status, _, body = await self.get(f'/watch/{self.MSG}/x.mkv{self.q}')
        html = body.decode()
        self.assertEqual(status, 200)
        self.assertIn(f'/probe/{self.MSG}/', html); self.assertIn(f'/aac/{self.MSG}/', html)
        self.assertIn("'mute'", html); self.assertIn("'volume'", html)
        for gone in ('wow.min.js', 'three.min.js', 'controlKit', 'StreamJs.js', 'src="script.js"'):
            self.assertNotIn(gone, html, 'slow / dead script is back: ' + gone)
        self.assertLess(len(html), 60000)
        await self.get(f'/watch/{self.MSG}/x.mkv{self.q}')
        self.assertEqual(self.lookups, 1, 'opening the page again must not ask Telegram again')

    @unittest.skipUnless(FFMPEG, 'ffmpeg not available')
    async def test_probe_finds_unplayable_audio(self):
        status, _, body = await self.get(f'/probe/{self.MSG}/x.mkv{self.q}')
        info = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(info['ok']); self.assertTrue(info['sound_fix']); self.assertTrue(info['sound_fix_available'])
        self.assertAlmostEqual(info['duration'], 12, delta=1)
        self.assertEqual(info['video']['codec'], 'h264')
        self.assertEqual([(a['codec'], a['language'], a['browser_ok']) for a in info['audio']],
                         [('eac3', 'Hindi', False), ('aac', 'English', True)])
        calls = len(self.session.calls)
        await self.get(f'/probe/{self.MSG}/x.mkv{self.q}')
        self.assertEqual(len(self.session.calls), calls, 'second check must come from the cache')

    @unittest.skipUnless(FFMPEG, 'ffmpeg not available')
    async def test_sound_fix_gives_playable_aac(self):
        status, headers, body = await self.get(f'/aac/{self.MSG}/x.mkv{self.q}&a=0&t=0')
        self.assertEqual((status, headers['Content-Type']), (200, 'video/mp4'))
        info, text, decode_errors = _streams(body)
        self.assertEqual(info['video']['codec'], 'h264')
        self.assertEqual([(a['codec'], a['channels']) for a in info['audio']], [('aac', 'stereo')])
        self.assertAlmostEqual(info['duration'] or 12, 12, delta=1.5)
        self.assertEqual(decode_errors.strip(), '', 'converted stream must decode cleanly')
        # start in the middle (seek) and pick the second audio track
        status, _, body = await self.get(f'/aac/{self.MSG}/x.mkv{self.q}&a=1&t=6')
        self.assertEqual(status, 200)
        info, _, decode_errors = _streams(body)
        self.assertEqual([a['codec'] for a in info['audio']], ['aac'])
        self.assertEqual(decode_errors.strip(), '')
        self.assertEqual((await self.get(f'/aac/{self.MSG}/x.mkv{self.q}&a=7'))[0], 404)
        self.assertEqual((await self.get(f'/aac/{self.MSG}/x.mkv?hash=zzzzzz'))[0], 403)
        self.assertEqual(self.route._aac_sem()._value, max(1, self.route.AAC_MAX_JOBS), 'every sound-fix slot must be free again')


if __name__ == '__main__':
    unittest.main(verbosity=2)
