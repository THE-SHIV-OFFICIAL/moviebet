"""Run without Telegram or Mongo credentials: python -m unittest test_indexall_media."""
import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


class MockCollection:
    def __init__(self):
        self.docs = {}

    async def find_one(self, query, projection=None):
        doc = self.docs.get(query["_id"]) if isinstance(query.get("_id"), str) else None
        return dict(doc) if doc else None

    async def update_one(self, query, update, upsert=False):
        self.docs.setdefault(query["_id"], {"_id": query["_id"]}).update(update.get("$set", {}))

    async def replace_one(self, query, doc, upsert=False):
        self.docs[query["_id"]] = dict(doc)


class Restricted(Exception):
    pass


class Flood(Exception):
    value = 0


def load_engine():
    modules = {}
    for name in ("pyrogram", "pyrogram.errors", "pyrogram.handlers", "pyrogram.types",
                 "database", "database.config_db", "info"):
        modules[name] = types.ModuleType(name)
    modules["pyrogram"].Client = object
    modules["pyrogram"].enums = types.SimpleNamespace(
        MessagesFilter=types.SimpleNamespace(VIDEO="video", PHOTO="photo", DOCUMENT="doc"))
    modules["pyrogram"].filters = types.SimpleNamespace()
    modules["pyrogram.errors"].ChatForwardsRestricted = Restricted
    modules["pyrogram.errors"].FloodWait = Flood
    modules["pyrogram.errors"].PeerIdInvalid = type("PeerIdInvalid", (Exception,), {})
    modules["pyrogram.handlers"].MessageHandler = object
    modules["pyrogram.types"].Message = object
    modules["database.config_db"].mdb = types.SimpleNamespace(
        db={"autoindex": MockCollection(), "indexed_media": MockCollection()})
    modules["info"].API_ID = 1
    modules["info"].API_HASH = "test"
    modules["info"].SLEEP_THRESHOLD = 0
    spec = importlib.util.spec_from_file_location("test_autoindex_engine", Path(__file__).parent / "util/autoindex.py")
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(mod)
    return mod


def msg(mid, field=None, mime="", name="", protected=False):
    m = types.SimpleNamespace(
        id=mid, chat=types.SimpleNamespace(id=-1001), empty=False, caption=None,
        video=None, photo=None, document=None, has_protected_content=protected,
    )
    if field:
        setattr(m, field, types.SimpleNamespace(mime_type=mime, file_name=name, file_size=123, file_unique_id=str(mid)))
    return m


class MockApp:
    def __init__(self, messages):
        self.messages = messages
        self.copies = []
        self.fail = set()
        self.restricted = set()
        self.hang = set()
        self.rate_limit = set()

    async def get_chat_history(self, src, limit=1):
        if self.messages:
            yield max(self.messages, key=lambda m: m.id)

    async def search_messages_count(self, src, filter):
        return len([m async for m in self.search_messages(src, filter=filter)])

    async def search_messages(self, src, filter):
        field = {"video": "video", "photo": "photo", "doc": "document"}[filter]
        for m in sorted(self.messages, key=lambda m: -m.id):
            if getattr(m, field):
                yield m

    async def get_messages(self, src, mid):
        return next((m for m in self.messages if m.id == mid), None)

    async def copy_message(self, dest, src, mid):
        if mid in self.hang:
            await asyncio.sleep(10)
        if mid in self.rate_limit:
            e = Flood()
            e.value = 100
            raise e
        if mid in self.restricted:
            raise Restricted()
        if mid in self.fail:
            raise RuntimeError("copy failure")
        self.copies.append((dest, src, mid))
        return types.SimpleNamespace(id=mid + 1000)


class IndexAllTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = load_engine()
        self.engine = self.module.AutoIndex()

    async def notify(self, job, final):
        pass

    async def run_job(self, **kwargs):
        self.engine.app = self.app
        await self.engine.start_job(-1001, -1002, self.notify, **kwargs)
        await self.engine._job_task
        return self.engine.job

    def test_native_and_document_classification(self):
        classify = self.engine.media_kind
        self.assertEqual(classify(msg(1, "video")), "video")
        self.assertEqual(classify(msg(2, "photo")), "photo")
        self.assertEqual(classify(msg(3, "document", "application/pdf")), "pdf")
        self.assertEqual(classify(msg(4, "document", "", "FILE.PDF")), "pdf")
        self.assertEqual(classify(msg(5, "document", "image/jpeg")), "photo")
        self.assertEqual(classify(msg(6, "document", "", "film.mkv")), "video")
        self.assertIsNone(classify(msg(7, "document", "text/plain", "hello.txt")))
        self.assertIsNone(classify(msg(8)))

    async def test_mixed_copy_and_fresh_dedup(self):
        self.app = MockApp([msg(1, "video"), msg(2, "photo"), msg(3, "document", "", "notes.pdf"),
                            msg(4, "document", "", "a.jpg"), msg(5, "document", "text/plain"),
                            msg(6, "video", protected=True), msg(7, "photo")])
        self.app.restricted.add(7)
        job = await self.run_job()
        self.assertEqual(job["status"], "done")
        self.assertEqual((job["video_copied"], job["photo_copied"], job["pdf_copied"]), (1, 2, 1))
        self.assertEqual(job["protected"], 2)
        self.assertEqual(job["skipped"], 1)
        self.assertEqual(len(self.app.copies), 4)
        self.assertEqual(len(self.module._media_col.docs), 4)
        record = self.module._media_col.docs["-1001:-1002:3"]
        self.assertEqual(record["destination_message_id"], 1003)
        self.assertEqual(record["media_type"], "pdf")
        job = await self.run_job(resume=False)
        self.assertEqual(job["dup"], 4)
        self.assertEqual(len(self.app.copies), 4)

    async def test_resume_retries_failed_and_incremental_run(self):
        self.app = MockApp([msg(1, "video"), msg(2, "video"), msg(3, "photo")])
        self.app.fail.add(1)
        job = await self.run_job()
        self.assertEqual(job["status"], "partial")
        self.assertEqual(job["copied"], 2)
        self.assertEqual(job["failed_ids"], [1])
        self.app.fail.clear()
        job = await self.run_job()
        self.assertEqual(job["status"], "done")
        self.assertEqual(len(self.app.copies), 3)
        self.app.messages.append(msg(4, "document", "", "new.pdf"))
        job = await self.run_job()
        self.assertEqual(job["pdf_copied"], 1)
        self.assertEqual(len(self.app.copies), 4)

    async def test_copy_timeout_does_not_block_other_items(self):
        self.module.COPY_TIMEOUT = 0.02
        self.app = MockApp([msg(1, "video"), msg(2, "video"), msg(3, "photo")])
        self.app.hang.add(2)
        job = await self.run_job()
        self.assertEqual(job["status"], "partial")
        self.assertEqual(job["scanned"], 3)
        self.assertEqual(job["failed_ids"], [2])
        self.assertEqual(job["copied"], 2)
        self.app.hang.clear()
        job = await self.run_job()
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["failed"], 0)
        self.assertEqual(job["copied"], 3)

    async def test_long_floodwait_pauses_without_losing_item(self):
        self.app = MockApp([msg(1, "video"), msg(2, "video")])
        self.app.rate_limit.add(2)
        job = await self.run_job()
        self.assertEqual(job["status"], "rate_wait")
        self.assertEqual(job["scanned"], 0)
        self.assertEqual(job.get("video_offset_id", 0), 0)
        self.assertGreater(job["retry_at"], 0)
        self.module._col.docs["job:-1001"]["retry_at"] = 0
        self.app.rate_limit.clear()
        job = await self.run_job()
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["copied"], 2)

    async def test_legacy_stuck_on_first_message_is_not_skipped(self):
        self.module._col.docs["job:-1001"] = {
            "_id": "job:-1001", "src": -1001, "dest": -1002, "status": "stopped",
            "last_id": 3, "next_id": 1, "video_offset_id": 2, "copied": 0, "scanned": 1,
        }
        self.app = MockApp([msg(1, "video"), msg(2, "video"), msg(3, "photo")])
        job = await self.run_job()
        self.assertEqual(job["copied"], 3)
        self.assertEqual(job["dup"], 0)

    async def test_legacy_job_backfills_new_types(self):
        self.module._col.docs["job:-1001"] = {
            "_id": "job:-1001", "src": -1001, "dest": -1002, "status": "done",
            "last_id": 3, "next_id": 4, "video_done": True, "doc_done": True, "copied": 1,
        }
        self.app = MockApp([msg(1, "video"), msg(2, "photo"), msg(3, "document", "", "a.pdf")])
        job = await self.run_job()
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["dup"], 1)
        self.assertEqual(job["copied"], 2)
        self.assertEqual([c[2] for c in self.app.copies], [2, 3])


if __name__ == "__main__":
    unittest.main()

