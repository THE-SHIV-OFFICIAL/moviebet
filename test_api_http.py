"""HTTP-level tests for /api/v1 (auth, brute-force block, burst limit, headers). Needs aiohttp. Run: python3 test_api_http.py"""
import asyncio, os, sys, types, unittest
sys.argv = sys.argv[:1]
import test_api_system as base            # installs the fake Mongo + env
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.modules.setdefault('utils', types.SimpleNamespace(temp=types.SimpleNamespace(U_NAME='bot')))
# load plugins/api_routes.py alone: plugins/__init__.py pulls in the whole bot (Telegram client, user DB ...)
_pkg = types.ModuleType('plugins'); _pkg.__path__ = [os.path.join(os.path.dirname(os.path.abspath(__file__)), 'plugins')]
sys.modules.setdefault('plugins', _pkg)
from plugins import api_routes as ar      # noqa: E402


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        ar.api_db.__init__('mongodb://x', 'httptest')
        ar._bursts.clear()
        self.key, _, _ = await ar.api_db.grant(1, 'beta')
        await ar.api_db.upsert_movie('F1', 'Pushpa 2 The Rule 2024 1080p Hindi', None, 10, 'video', 'video/mp4')
        app = web.Application(middlewares=[ar.cors_middleware]); app.add_routes(ar.api_routes)
        self.c = TestClient(TestServer(app)); await self.c.start_server()

    async def asyncTearDown(self): await self.c.close()

    async def test_auth_and_headers(self):
        r = await self.c.get('/api/v1/movies?q=pushpa', headers={'X-API-Key': self.key})
        self.assertEqual(r.status, 200); j = await r.json(); self.assertEqual(j['total'], 1)
        self.assertEqual(r.headers['Cache-Control'], 'no-store'); self.assertEqual(r.headers['X-Content-Type-Options'], 'nosniff')
        self.assertIn('X-RateLimit-Remaining', r.headers); self.assertNotIn('file_id', str(j))
        r = await self.c.get('/api/v1/movies', headers={'Authorization': 'Bearer ' + self.key}); self.assertEqual(r.status, 200)

    async def test_query_key_disabled_by_default(self):
        r = await self.c.get('/api/v1/me?api_key=' + self.key); self.assertEqual(r.status, 401)

    async def test_burst_limit(self):
        codes = [(await self.c.get('/api/v1/me', headers={'X-API-Key': self.key})).status for _ in range(ar.API_BURST_PER_SEC + 3)]
        self.assertEqual(codes.count(200), ar.API_BURST_PER_SEC); self.assertIn(429, codes)

    async def test_bad_movie_id(self):
        r = await self.c.get("/api/v1/movies/../../etc", headers={'X-API-Key': self.key}); self.assertIn(r.status, (404,))
        r = await self.c.get("/api/v1/movies/zzzz", headers={'X-API-Key': self.key}); self.assertEqual(r.status, 404)

    async def test_category_filter(self):
        h = {'X-API-Key': self.key}
        await ar.api_db.upsert_movie('F2', '[SubsPlease] One Piece - 1071 (1080p).mkv', None, 20, 'video', 'video/x-matroska', enrich=False)
        await ar.api_db.upsert_movie('F3', 'Squid.Game.S01E01.KOREAN.1080p.NF.WEB-DL.DDP5.1.mkv', None, 30, 'video', 'video/x-matroska', enrich=False)
        await ar.api_db.upsert_movie('F4', 'Motu Patlu Cartoon Episode 12 Hindi.mp4', None, 40, 'video', 'video/mp4', enrich=False)
        for cat, name in (('anime', 'One Piece S01E1071'), ('kdrama', 'Squid Game S01E01'), ('k-drama', 'Squid Game S01E01'),
                          ('cartoon', 'Motu Patlu Cartoon S01E12'), ('movie', 'Pushpa 2 The Rule')):
            ar._bursts.clear()
            j = await (await self.c.get('/api/v1/movies?category=' + cat, headers=h)).json()
            self.assertEqual([(m['name'], m['category']) for m in j['results']],
                             [(name, 'kdrama' if cat == 'k-drama' else cat)], cat)
        r = await self.c.get('/api/v1/movies?category=nonsense', headers=h); self.assertEqual(r.status, 400)
        j = await (await self.c.get('/api/v1/movies?q=one piece', headers=h)).json()
        self.assertEqual((j['results'][0]['season'], j['results'][0]['episode'], j['results'][0]['type_label']), (1, 1071, 'series'))

    async def test_internal_error_answers_clean_json(self):
        async def boom(*a, **k): raise RuntimeError('database went away')
        old, ar.api_db.search_movies = ar.api_db.search_movies, boom
        try:
            r = await self.c.get('/api/v1/movies', headers={'X-API-Key': self.key})
            self.assertEqual(r.status, 503); j = await r.json()
            self.assertEqual((j['success'], j['error']['code']), (False, 'temporarily_unavailable'))
            self.assertNotIn('database went away', str(j)); self.assertEqual(r.headers['Retry-After'], '5')
        finally:
            ar.api_db.search_movies = old
        r = await self.c.get('/api/v1/movies', headers={'X-API-Key': self.key}); self.assertEqual(r.status, 200)

    async def test_deleted_stream_copy_gets_a_new_link(self):
        mid = (await ar.api_db.movies.find_one({'file_id': 'F1'}))['_id']
        await ar.api_db.set_stream(mid, 555, 'abcdef', 'x.mkv')
        self.assertEqual(await ar.api_db.clear_stream(555), 1)
        self.assertFalse((await ar.api_db.get_movie(mid)).get('stream_msg_id'))

if __name__ == '__main__':
    unittest.main(verbosity=2)
