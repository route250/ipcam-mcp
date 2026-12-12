import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import numpy as np

from ipcam_mcp.audio import Session
from ipcam_mcp.face import FaceModels, FaceObserver, Observation, unit
from ipcam_mcp.identities import FaceIdentities
from ipcam_mcp.state import CameraState, Settings
from ipcam_mcp.visual import Vision


def vector(index):
    return np.eye(1, 128, index, dtype=np.float32)[0]


class MatchTest(unittest.TestCase):
    def test_feature_distance_setting(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ipcam.json"
            config = {"lan_cidr": "192.168.1.0/24", "camera_host": "192.168.1.123"}
            path.write_text(json.dumps(config))
            self.assertEqual(Settings.load(path).face_sample_min_distance, .10)
            path.write_text(json.dumps(dict(config, face_sample_min_distance=.25)))
            self.assertEqual(Settings.load(path).face_sample_min_distance, .25)
            for invalid in (0, 2.1, True, None):
                path.write_text(json.dumps(dict(config, face_sample_min_distance=invalid)))
                with self.assertRaisesRegex(ValueError, "face_sample_min_distance"):
                    Settings.load(path)

            path.write_text(json.dumps(config))
            self.assertEqual(Settings.load(path).face_match_max_distance, .50)
            for invalid in (0, .10, 2.1, True, None):
                path.write_text(json.dumps(dict(config, face_match_max_distance=invalid)))
                with self.assertRaisesRegex(ValueError, "face_match_max_distance"):
                    Settings.load(path)

    def test_legacy_database_cannot_mix_old_and_new_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FaceIdentities(Path(directory))
            with closing(sqlite3.connect(store.path)) as db, db:
                db.execute("CREATE TABLE identities (model TEXT, face_id TEXT, features BLOB)")
            with self.assertRaisesRegex(ValueError, "Legacy identities"):
                store.resolve("model", (vector(0), vector(0)))
            with closing(sqlite3.connect(store.path)) as db:
                self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [("identities",)])

    def test_drop_historical_ids_keeps_current_assignments_and_allocation_counter(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FaceIdentities(Path(directory))
            with closing(sqlite3.connect(store.path)) as db, db:
                db.execute("CREATE TABLE face_features (id INTEGER PRIMARY KEY, model TEXT, feature BLOB, "
                           "recorded_at TEXT, person_id INTEGER, original_person_id INTEGER NOT NULL)")
                db.execute("CREATE TABLE face_links (model TEXT, a INTEGER, b INTEGER)")
                db.execute("INSERT INTO face_links VALUES ('m', 2, 3)")
                db.execute("CREATE TABLE face_id_sequence (id INTEGER PRIMARY KEY, last_id INTEGER)")
                db.execute("INSERT INTO face_id_sequence VALUES (1, 9)")
                for i, current in enumerate([2, 3]):
                    db.execute("INSERT INTO face_features VALUES (?, 'm', ?, ?, ?, 3)",
                               (i+1, vector(i).tobytes(), f"t{i}", current))
            with self.assertRaisesRegex(RuntimeError, "abort"):
                with store.transaction():
                    raise RuntimeError("abort")
            with closing(sqlite3.connect(store.path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM face_links").fetchone(), (1,))
            with store.transaction() as db:
                self.assertEqual([r[1] for r in db.execute("PRAGMA table_info(face_features)")],
                                 ["id", "model", "feature", "recorded_at", "person_id"])
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='face_links'").fetchone())
                self.assertEqual(db.execute("SELECT * FROM face_features ORDER BY id").fetchall(),
                                 [(1, "m", vector(0).tobytes(), "t0", 2), (2, "m", vector(1).tobytes(), "t1", 3)])
            for index, expected in enumerate(("2", "3", "10")):
                self.assertEqual(store.resolve("m", (vector(index),)*2), ("matched", expected))

    def test_reassign_all_current_ids_in_model_with_inclusive_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FaceIdentities(Path(directory))
            a, b, c = vector(0), vector(1), vector(2)
            boundary = .5*b + np.float32(np.sqrt(.75))*c
            outside = .49*b + np.float32(np.sqrt(1-.49**2))*c
            with store.transaction() as db:
                for key, feature in [(2, a), (3, b), (3, boundary), (3, outside), (4, b)]:
                    store.save(db, "m", key, feature, "t")
                store.save(db, "other", 3, b, "t")
                self.assertEqual(store.reassign_nearby(db, "m", 2, (b,)), 3)
                self.assertEqual(store.reassign_nearby(db, "m", 2, (b,)), 0)
                ids = [row[0] for row in db.execute("SELECT person_id FROM face_features ORDER BY id")]
                self.assertEqual(ids, [2, 2, 2, 3, 2, 3])

    def test_all_distinct_features_survive_reopen(self):
        a = vector(0)
        with tempfile.TemporaryDirectory() as directory:
            store = FaceIdentities(Path(directory))
            store.resolve("model", (a, a))
            for i in range(1, 7):
                sample = .8*a + .6*vector(i)
                self.assertEqual(store.resolve("model", (sample, sample)), ("matched", "1"))
            with FaceIdentities(Path(directory)).transaction() as db:
                self.assertEqual(db.execute("SELECT person_id, count(*) FROM face_features GROUP BY person_id"
                                            ).fetchall(), [(1, 7)])

    def test_both_distance_boundaries_and_recorded_times(self):
        a, b = vector(0), vector(1)
        with tempfile.TemporaryDirectory() as directory:
            store = FaceIdentities(Path(directory))
            times = ("2026-12-12T01:02:03.000+00:00", "2026-12-12T01:02:03.500+00:00")
            for score, count, person in ((.91, 1, "1"), (.90, 1, "1"), (.89, 2, "1"),
                                         (.50, 2, "1"), (.49, 2, "2")):
                with self.subTest(score=score):
                    with store.transaction() as db:
                        db.execute("DELETE FROM face_features")
                        db.execute("UPDATE face_id_sequence SET last_id=0")
                    f = np.float32(score)*a + np.float32((1-score**2)**.5)*b
                    store.resolve("model", (a, a), recorded_at=times)
                    self.assertEqual(store.resolve("model", (f, f), recorded_at=times[::-1]), ("matched", person))
                    with store.transaction() as db:
                        rows = db.execute("SELECT recorded_at,feature,person_id FROM face_features ORDER BY id").fetchall()
                    self.assertEqual(len(rows), count)
                    self.assertEqual(rows[0], (times[0], a.astype("<f4").tobytes(), 1))
                    if count == 2:
                        self.assertEqual(rows[1], (times[1], f.astype("<f4").tobytes(), int(person)))

    def test_duplicate_search_uses_stored_rows_only_and_includes_older_samples(self):
        a, b = vector(0), vector(1)
        skipped = .92*a + np.float32(np.sqrt(1-.92**2))*b
        novel = .8*a + .6*b
        near_old = .91*a - np.float32(np.sqrt(1-.91**2))*b
        self.assertLess(1 - skipped @ novel, .10)
        self.assertGreater(1 - a @ novel, .10)
        self.assertGreater(1 - novel @ near_old, .10)
        self.assertLess(1 - a @ near_old, .10)
        with tempfile.TemporaryDirectory() as directory:
            store = FaceIdentities(Path(directory))
            store.resolve("m", (a, a), recorded_at=("t0", "t1"))
            store.resolve("m", (skipped, novel), recorded_at=("t2", "t3"))
            store.resolve("m", (near_old, near_old), recorded_at=("t4", "t5"))
            with store.transaction() as db:
                rows = db.execute("SELECT recorded_at, feature FROM face_features ORDER BY id").fetchall()
                self.assertEqual(rows, [("t0", a.tobytes()), ("t3", novel.tobytes())])

    def test_new_sample_immediately_extends_pair_and_duplicate_is_skipped(self):
        a, b = vector(0), vector(1)
        middle, side = .8*a + .6*b, .28*a + .96*b
        with tempfile.TemporaryDirectory() as directory:
            store = FaceIdentities(Path(directory))
            store.resolve("model", (a, a))
            self.assertEqual(store.resolve("model", (middle, side)), ("matched", "1"))
            self.assertEqual(store.resolve("model", (side, side)), ("matched", "1"))
            with store.transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM face_features").fetchone(), (3,))

    def test_nearest_wins_even_when_margin_is_below_point_zero_eight(self):
        a, b = vector(0), vector(1)
        with tempfile.TemporaryDirectory() as directory:
            store = FaceIdentities(Path(directory))
            store.resolve("model", (a, a))
            store.resolve("model", (b, b))
            f = unit(.69*a + .71*b)
            self.assertEqual(store.resolve("model", (f, f)), ("matched", "2"))

    def test_custom_thresholds_apply_to_match_and_duplicate(self):
        a, b = vector(0), vector(1)
        with tempfile.TemporaryDirectory() as directory:
            store = FaceIdentities(Path(directory), .25, .35)
            store.resolve("model", (a, a))
            f = .8*a + .6*b
            self.assertEqual(store.resolve("model", (f, f)), ("matched", "1"))
            other = .6*a + .8*b
            self.assertEqual(store.resolve("model", (other, other)), ("matched", "2"))
            with store.transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM face_features").fetchone(), (2,))

    def test_automatic_id_has_to_agree_in_two_frames_and_survives_reopen(self):
        a, b = vector(0), vector(1)
        with tempfile.TemporaryDirectory() as directory:
            store = FaceIdentities(Path(directory))
            self.assertEqual(store.resolve("model", (a, b)), ("ambiguous", None))
            self.assertFalse(store.path.exists())
            status, first_id = store.resolve("model", (a, a))
            self.assertEqual(status, "matched")
            self.assertEqual(first_id, "1")
            store = FaceIdentities(Path(directory))
            self.assertEqual(store.resolve("model", (a, a)), ("matched", first_id))
            self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(store.resolve("model", (b, b))[1], "2")
            self.assertEqual(store.resolve("new-model", (a, a))[1], "3")
            self.assertEqual(store.resolve("model", (a, unit(a+b))), ("ambiguous", None))
            self.assertEqual(store.resolve("model", (a, a), {first_id}), ("ambiguous", None))

    def test_detection_never_matches_a_crowd_or_unstable_face(self):
        def face(x):
            return np.array([x, 0, 60, 60])
        model = FaceModels.__new__(FaceModels)
        model.embedding = lambda *_: self.fail("Do not identify rejected frames")
        self.assertEqual(model.pair_features(((None, []), (None, []))), ("not_found", None))
        self.assertEqual(model.pair_features(((None, [face(0), face(90)]), (None, [face(0)]))), ("ambiguous", None))
        self.assertEqual(model.pair_features(((None, [face(0)]), (None, [face(90)]))), ("ambiguous", None))


class AsyncFaceTest(unittest.IsolatedAsyncioTestCase):
    async def test_no_frame_reports_unavailable(self):
        state = CameraState(None)
        self.assertEqual(await Vision(state, Path("/n/a")).observe(), Observation())

    async def test_event_preserves_id_and_does_not_wait_for_identification(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def observe(*, allow_search):
            started.set()
            await release.wait()
            return Observation("matched", "known-test", "detected")

        session = Session(None, face_observer=SimpleNamespace(observe=observe))
        try:
            task = session.face_task = asyncio.create_task(session.identify_face(7))
            await asyncio.wait_for(started.wait(), 1)
            session.emit("transcription_result", id=7, text="テスト")
            self.assertEqual((await session.events.get())[0], "transcription_result")
            release.set()
            await task
            self.assertEqual(await session.events.get(),
                             ("face_result", {"transcription_id": 7, "status": "matched", "face_id": "known-test",
                                              "presence": "detected", "face_boxes": ()}))
        finally:
            session.close()
            await session.wait_closed()


class SweepTest(unittest.IsolatedAsyncioTestCase):
    def setup_observer(self, replies, pan=2000):
        state = SimpleNamespace(host="camera", ptz_state="idle", video_id=0)
        controller = SimpleNamespace(operator_motion_id=0, read_steps=AsyncMock(return_value={"pan_steps": pan}),
                                     goto=AsyncMock())
        observer = FaceObserver(state, None, controller)
        observer.observe_at = AsyncMock(side_effect=replies)
        return observer, controller

    async def test_sweep_miss_restores_origin(self):
        observer, ptz = self.setup_observer([Observation("not_found", presence="not_detected")] * 3)
        self.assertEqual((await observer.observe()).status, "not_found")
        self.assertEqual([call.args for call in ptz.goto.await_args_list],
                         [(1307, None), (2693, None), (2000, None)])
        self.assertTrue(all(call.kwargs == {"steps": True, "face_guard": ("camera", 0)}
                            for call in ptz.goto.await_args_list))
        self.assertTrue(observer.observe_at.await_args_list[1].kwargs["settled"])

    async def test_sweep_hit_holds_pose_and_respects_limit(self):
        observer, ptz = self.setup_observer([Observation("not_found", presence="not_detected"),
                                                   Observation("unknown", presence="detected")], pan=10)
        self.assertEqual((await observer.observe()).status, "unknown")
        ptz.goto.assert_awaited_once_with(703, None, steps=True, face_guard=("camera", 0))

    async def test_manual_operation_prevents_further_moves_or_restore(self):
        observer, ptz = self.setup_observer([Observation("not_found", presence="not_detected")] * 3)

        async def move(*args, **kwargs):
            ptz.operator_motion_id += 1

        ptz.goto.side_effect = move
        self.assertEqual(await observer.observe(), Observation())
        ptz.goto.assert_awaited_once()

    async def test_not_found_cannot_move_unless_enabled_for_this_turn(self):
        observer, ptz = self.setup_observer([Observation("not_found", presence="not_detected")])
        self.assertEqual((await observer.observe(allow_search=False)).status, "not_found")
        ptz.goto.assert_not_awaited()

    async def test_body_detection_without_face_prevents_search(self):
        body = Observation("not_found", presence="detected")
        observer, ptz = self.setup_observer([body])
        self.assertEqual(await observer.observe(), body)
        ptz.goto.assert_not_awaited()


class FaceQueryTest(unittest.IsolatedAsyncioTestCase):
    async def test_face_search_requires_transcription_but_motion_does_not(self):
        from unittest.mock import patch
        from fastapi import FastAPI, HTTPException
        from ipcam_mcp.audio import Audio

        app = FastAPI()
        state = SimpleNamespace(settings=SimpleNamespace(state_path=Path("/config/state.json")))
        controller = object()
        audio = Audio(state, {"camera": object()}, "camera", controller=controller)
        audio.attach(app)
        query = app.openapi()["paths"]["/audio"]["get"]["parameters"]
        self.assertEqual({p["name"] for p in query}, {"transcribe", "source", "face_search", "motion"})
        endpoint = next(route.endpoint for route in app.routes if getattr(route, "path", None) == "/audio"
                        and "GET" in route.methods)
        request = SimpleNamespace(query_params={})
        with self.assertRaises(HTTPException) as caught:
            await endpoint(request, face_search=True)
        self.assertEqual(caught.exception.status_code, 400)
        with patch("ipcam_mcp.audio.Session") as session, patch("ipcam_mcp.audio.SessionResponse"):
            await endpoint(request, transcribe=True, face_search=True)
            observer = session.call_args.kwargs["face_observer"]
            self.assertIs(observer.controller, controller)
            self.assertEqual(observer.vision.directory, Path("/config/face"))
            audio.session = None
            await endpoint(request, motion=True)
            self.assertIs(session.call_args.kwargs["motion_observer"], observer.vision)
            self.assertIsNone(session.call_args.kwargs["face_observer"])
