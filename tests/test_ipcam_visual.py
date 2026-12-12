import asyncio
from collections import deque
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI, HTTPException
import numpy as np

from ipcam_mcp.audio import Audio, sse
from ipcam_mcp.face import FaceModels, Observation
from ipcam_mcp.ptz import Controller
from ipcam_mcp.regions import estimated_angles, event_regions
from ipcam_mcp.state import CameraState, Sample, Settings
from ipcam_mcp.tracking import FaceTracker
from ipcam_mcp.visual import EventImages, PersonDetector, Vision


class RegionTest(unittest.TestCase):
    def test_scene_angles_round_only_after_projection(self):
        state = CameraState(None)
        state.publish(b"frame")
        position = state.frame.status["position"]
        position.update(status="ok", pan_degrees=26.321951, tilt_degrees=48.255319)
        tracker = FaceTracker()
        box = (366, 79, 125, 141)
        tracker.associate([box], state.frame.received)
        for tracks, boxes, field in ((tracker.tracks, (), "faces"), ([], tracker.tracks, "persons")):
            data = event_regions(state.frame, None, tracks, boxes, motion=True)
            self.assertEqual((data["camera"]["pan_degrees"], data["camera"]["tilt_degrees"]), (26.3, 48.3))
            self.assertEqual(data[field][0]["estimated_angles"],
                             dict(pan_degrees=49.1, tilt_degrees=47.7, pan_range_degrees=[35.7, 62.0],
                                  tilt_range_degrees=[41.5, 53.4]))
        self.assertEqual((position["pan_degrees"], position["tilt_degrees"]), (26.321951, 48.255319))

    def test_camera_projection_ranges_wrap_and_clip(self):
        camera = dict(status="ok", horizontal_fov_degrees=77, vertical_fov_degrees=20,
                      pan_degrees=170, tilt_degrees=0)
        self.assertEqual(estimated_angles(camera, (640, 360), (-10, -5, 660, 370)),
                         dict(pan_degrees=170, tilt_degrees=0, pan_range_degrees=[131.5, -151.5],
                              tilt_range_degrees=[-10, 10]))
        camera.update(pan_degrees=45, tilt_degrees=30)
        center = estimated_angles(camera, (640, 360), (300, 160, 40, 40))
        self.assertEqual((center["pan_degrees"], center["tilt_degrees"]), (45, 30))
        right = estimated_angles(camera, (640, 360), (440, 160, 80, 40))
        self.assertGreater(right["pan_degrees"], 45)
        self.assertLess(right["tilt_degrees"], 30)
        camera.update(tilt_degrees=90)
        overhead = estimated_angles(camera, (640, 360), (300, 160, 40, 40))
        self.assertEqual(overhead["pan_range_degrees"], [-180, 180])
        self.assertEqual(overhead["tilt_range_degrees"][1], 90)

    def test_angles_use_frame_position_and_never_publish_a_stale_motion_id(self):
        state = CameraState(None)
        state.position = Sample.now(dict(pan_steps=2020, tilt_steps=891))
        state.publish(b"first")
        first = state.frame
        state.position = None
        state.publish(b"second")
        tracker = FaceTracker()
        tracker.associate([(280, 140, 80, 80)], first.received)
        track, = tracker.tracks
        track.face_id = "1"
        data = event_regions(first, None, [track], (), motion=True)
        self.assertEqual(data["camera"]["status"], "ok")
        self.assertEqual(data["faces"][0]["estimated_angles"]["pan_degrees"], 0)
        self.assertNotIn("face_id", data["faces"][0])
        track.checked_at = first.received
        self.assertEqual(event_regions(first, None, [track], (), motion=True)["faces"][0]["face_id"], "1")
        missing = event_regions(state.frame, None, [track], [track], motion=False)
        self.assertEqual(missing["camera"]["status"], "unavailable")
        self.assertIsNone(missing["camera"]["tilt_degrees"])
        self.assertIsNone(missing["faces"][0]["estimated_angles"])
        self.assertIsNone(missing["persons"][0]["estimated_angles"])

    def test_fov_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "server.json"
            config = dict(lan_cidr="192.168.1.0/24", camera_host="192.168.1.123",
                          horizontal_fov_degrees=90, vertical_fov_degrees=60)
            path.write_text(json.dumps(config))
            settings = Settings.load(path)
            self.assertEqual((settings.horizontal_fov_degrees, settings.vertical_fov_degrees), (90, 60))
            for key in ("horizontal_fov_degrees", "vertical_fov_degrees"):
                for value in (0, 180, True, None, -30):
                    path.write_text(json.dumps({**config, key: value}))
                    with self.assertRaisesRegex(ValueError, key):
                        Settings.load(path)

    def test_yolox_person_scores_grids_and_duplicate_suppression(self):
        output = np.zeros((1, 1260, 85), np.float32)
        # Stride 8 and 16 predict overlapping people. Keep the higher product score.
        output[0, 10*40 + 10, :6] = [.5, 0, np.log(12), np.log(12), .8, .8]
        output[0, 960 + 5*20 + 5, :6] = [0, 0, np.log(6), np.log(6), .95, .9]
        output[0, 1200 + 3*10 + 7, :6] = [0, 0, np.log(3), np.log(3), .9, .5]
        output[0, 0, 4:7] = [.4, .8, 1.]  # person score .32, another class scores .40
        results = PersonDetector.decode_boxes(output, (640, 360), (320, 180))
        self.assertEqual([box for box, _ in results], [(64, 64, 192, 192), (352, 96, 192, 192)])
        np.testing.assert_allclose([score for _, score in results], [.855, .45])

    def test_yolox_visible_area_boundary_before_duplicate_suppression(self):
        output = np.zeros((1, 1260, 85), np.float32)
        # Both centres are at the top left. Only a quarter of each box is visible.
        output[0, 0, :6] = [0, 0, np.log(179/8), np.log(24), 1, 1]
        output[0, 1, :6] = [-1, 0, np.log(180/8), np.log(24), 1, .45]
        for scale in (1, 2):
            hits = PersonDetector.decode_boxes(output, (640*scale, 360*scale), (320, 180))
            self.assertEqual([box for box, _ in hits], [(0, 0, 180*scale, 192*scale)])
        output[0, 1, 5] = .449
        self.assertEqual(PersonDetector.decode_boxes(output, (640, 360), (320, 180)), ())

    def test_yolox_clips_edges_and_ignores_padding_and_invalid_predictions(self):
        output = np.zeros((1, 1260, 85), np.float32)
        output[0, 0, :6] = [0, 0, np.log(24), np.log(24), .9, .9]
        output[0, 22*40+39, :6] = [.5, .5, np.log(26), np.log(24), .8, .9]
        output[0, 23*40+10, :6] = [0, .5, 0, 0, 1, 1]
        output[0, 1, :6] = [np.nan, 0, 0, 0, 1, 1]
        output[0, 2, :6] = [0, 0, 1000, 0, 1, 1]
        results = PersonDetector.decode_boxes(output, (640, 360), (320, 180))
        self.assertEqual([box for box, _ in results], [(0, 0, 192, 192), (424, 168, 216, 192)])
        with self.assertRaisesRegex(ValueError, "YOLOX"):
            PersonDetector.decode_boxes(output[:, :-1], (640, 360), (320, 180))

    def test_yolox_uses_bgr_and_bottom_padding(self):
        cv = Mock()
        cv.resize.side_effect = lambda image, size: image[::2, ::2]
        cv.dnn.blobFromImage.side_effect = lambda image: image
        with patch.dict("sys.modules", cv2=cv):
            detector = PersonDetector(Path("yolox_nano.onnx"))
        detector.model.forward.return_value = np.zeros((1, 1260, 85), np.float32)
        image = np.full((360, 640, 3), [25, 50, 75], np.uint8)
        self.assertEqual(detector.boxes(image), ())
        cv.dnn.blobFromImage.assert_called_once()
        padded, = cv.dnn.blobFromImage.call_args.args
        self.assertEqual(padded.shape, (192, 320, 3))
        self.assertTrue(np.all(padded[:180] == [25, 50, 75]))
        self.assertTrue(np.all(padded[180:] == 114))


class VisualTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        settings = SimpleNamespace(state_path=Path("/config/state.json"),
                                   motion_interval_seconds=.02, motion_pixel_delta=24,
                                   motion_changed_fraction=.03)
        self.state = CameraState(settings)
        self.state.host = "127.0.0.1"
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.vision = Vision(self.state, Path(directory.name))
        self.vision.gray = lambda jpeg: np.full((2, 2), jpeg[0], dtype=np.uint8)

    async def test_browser_uses_one_tracker_and_hands_off_to_motion_session(self):
        self.vision.face = SimpleNamespace(fingerprint="model", faces=lambda jpeg: (None, [(5, 10, 80, 90)]))
        self.vision.person = Mock()
        self.vision.person.boxes.return_value = (((0, 0, 150, 300), .8), ((300, 60, 130, 280), .70))
        self.vision.face_feature = lambda image, face: np.eye(128, dtype=np.float32)[0]
        self.state.publish(b"first")
        self.assertIsNone(self.vision.detections())
        task = self.vision.preview_task
        self.addAsyncCleanup(self.vision.stop_preview)
        self.vision.detections()
        self.assertIs(task, self.vision.preview_task)

        async def result():
            async with asyncio.timeout(2):
                while True:
                    data = self.vision.detections()
                    if data and data["frame_id"] == self.state.frame_id:
                        return data
                    await asyncio.sleep(.01)

        first = await result()
        self.assertEqual(first["faces"], [dict(track_id=1, box=(5, 10, 80, 90))])
        self.assertEqual(first["persons"], [dict(track_id=2, box=(300, 60, 130, 280))])
        await asyncio.sleep(.51)
        self.state.publish(b"first")
        face, = (await result())["faces"]
        self.assertEqual((face["track_id"], face["face_id"]), (1, "000001"))
        self.state.view_changed()
        self.assertIsNone(self.vision.detections())
        self.state.publish(b"second")
        self.vision.scan_faces = lambda frame: (None, [])
        self.vision.scan = Mock(return_value=((None, []), "detected", (((10, 20, 130, 280), .75),)))
        events = Mock()
        session = asyncio.create_task(self.vision.monitor(events))
        try:
            data = await result()
            self.assertTrue(task.done())
            self.assertIsNone(self.vision.preview_task)
            self.assertEqual(data["faces"], [])
            self.assertEqual(data["persons"], [dict(track_id=1, box=(10, 20, 130, 280))])
            events.assert_not_called()
            self.vision.scan.return_value = ((None, []), "not_detected", ())
            self.state.publish(b"second")
            self.assertEqual((await result())["persons"], [])
            events.assert_not_called()
        finally:
            session.cancel()
            await asyncio.gather(session, return_exceptions=True)
        self.assertIsNone(self.vision.preview)

    async def test_preview_stops_after_last_poll_and_drops_old_boxes(self):
        self.vision.scan_faces = lambda frame: (None, [])
        self.vision.scan = Mock(return_value=((None, []), "not_detected", ()))
        self.state.publish(b"image")
        self.vision.preview = (self.state.view_id, monotonic()-2, {"faces": [1]})
        self.assertIsNone(self.vision.detections())
        self.vision.preview_until = 0
        await asyncio.wait_for(self.vision.preview_task, 1)
        self.assertIsNone(self.vision.preview)

    async def test_faces_skip_person_and_use_distinct_after_frames(self):
        faces = [np.array([0, 0, 60, 60])]
        decoded = (None, faces)
        self.vision.face = Mock()
        self.vision.face.faces.return_value = decoded
        self.vision.face.pair_features.side_effect = lambda frames: FaceModels.pair_features(self.vision.face, frames)
        a, b = np.eye(128, dtype=np.float32)[:2]
        self.vision.face.embedding.side_effect = [a, .8*a + .6*b]
        self.vision.face.fingerprint = "model"
        self.vision.person = Mock()
        self.state.publish(b"before")
        self.state.publish(b"after")
        first = self.state.frame = replace(self.state.frame, received=monotonic() - .2)
        observation = asyncio.create_task(self.vision.observe(first))
        self.state.publish(b"too-soon")
        self.state.frame = replace(self.state.frame, received=first.received + .01)
        await asyncio.sleep(.01)
        self.assertFalse(observation.done())
        self.state.publish(b"second")
        result = await asyncio.wait_for(observation, 1)
        self.assertEqual(result.status, "matched")
        self.assertIsNotNone(result.face_id)
        self.assertIs(result.frame, first)
        self.assertEqual([call.args[0] for call in self.vision.face.faces.call_args_list], [b"after", b"second"])
        self.vision.person.boxes.assert_not_called()
        with self.vision.identities.transaction() as db:
            timestamps = db.execute("SELECT recorded_at FROM face_features ORDER BY id").fetchall()
        self.assertEqual(timestamps, [(frame.status["frame"]["received_at_utc"],)
                                      for frame in (first, self.state.frame)])

    async def test_view_change_prevents_face_id(self):
        self.state.publish(b"before")
        frame = self.state.frame
        entered, release = asyncio.Event(), asyncio.Event()

        async def run_model(*args):
            entered.set()
            await release.wait()
            return (None, [np.array([0, 0, 60, 60])]), "detected", ()

        self.vision.run_model = run_model
        observation = asyncio.create_task(self.vision.observe(frame))
        await entered.wait()
        self.state.clear_frame()
        self.state.publish(b"after")
        release.set()
        self.assertEqual(await observation, Observation(frame=frame))

    async def test_motion_and_stop_events_with_session_jpegs(self):
        def gray(jpeg):
            image = np.zeros(200, dtype=np.uint8)
            image[:29] = jpeg[0]
            return image

        self.vision.gray = gray
        self.vision.face = Mock()
        self.vision.face.faces.return_value = (object(), [])
        self.vision.person = Mock()
        self.vision.person.boxes.return_value = (((220, 80, 200, 200), .8),)
        self.state.position = Sample.now(dict(pan_steps=2020, tilt_steps=891))
        self.vision.observe = AsyncMock(side_effect=lambda frame, **kwargs: Observation(
            "not_found", presence="not_detected", frame=frame))
        audio = Audio(self.state, {}, "camera")
        audio.vision = self.vision
        app = FastAPI()
        audio.attach(app)
        endpoints = {route.path: route.endpoint for route in app.routes if hasattr(route, "endpoint")}
        response = await endpoints["/session"](SimpleNamespace(), motion=True)
        stream = response.body_iterator
        try:
            await anext(stream)
            request = SimpleNamespace(headers={"x-audio-session": audio.session.token})

            async def event(event_name):
                event_type, payload, *_ = (await asyncio.wait_for(anext(stream), 1)).splitlines()
                self.assertEqual(event_type, f"event: {event_name}")
                return json.loads(payload.removeprefix("data: "))

            self.state.publish(b"\x01")
            await asyncio.sleep(.04)
            self.state.publish(b"\xff")
            motion = await event("scene_changed")
            self.assertIs(motion["motion_detected"], True)
            self.assertIs(motion["people_changed"], False)
            for key in ("face_ids", "added_face_ids", "removed_face_ids"):
                self.assertEqual(motion[key], [])
            self.assertNotIn("after", motion)
            self.assertNotIn("changed_fraction", motion)
            self.assertIs(type(motion["changed_percent"]), int)
            self.assertEqual(motion["changed_percent"], 15)
            self.assertEqual(motion["presence"], "detected")
            self.assertEqual(motion["camera"]["pan_degrees"], 0)
            self.assertEqual(motion["camera"]["tilt_degrees"], 0)
            self.assertEqual(motion["camera"]["horizontal_fov_degrees"], 77)
            self.assertEqual(motion["faces"], [])
            person, = motion["persons"]
            self.assertEqual(person["box"], [220, 80, 200, 200])
            self.assertEqual(person["estimated_angles"]["pan_degrees"], 0)
            self.assertEqual(person["estimated_angles"]["tilt_degrees"], 0)
            self.vision.person.boxes.return_value = ()
            self.state.publish(bytes([1]))
            gone = await event("scene_changed")
            self.assertEqual(gone["persons"], [])
            self.assertEqual(gone["presence"], "not_detected")
            get_image = endpoints["/session/frames/{identifier}"]
            for key, jpeg in (("before", b"\x01"), ("frame", b"\xff")):
                image = await get_image(motion[key]["id"], request)
                self.assertEqual(image.body, jpeg)
                self.assertEqual(image.media_type, "image/jpeg")
            with self.assertRaises(HTTPException) as no_auth:
                await get_image(motion["before"]["id"], SimpleNamespace(headers={}))
            self.assertEqual(no_auth.exception.status_code, 404)

            controller = Controller(self.state)
            controller.reserve(object(), "manual")
            self.state.publish(b"\x01")  # Moving
            controller.motion_sent.set()
            await controller.finish(self.state.host, stopped=True)
            self.state.publish(b"\x01")  # Within the settle window
            self.assertEqual(self.state.settled_frames, [])
            self.state.settled_at = monotonic() - .01
            self.state.publish(b"\x01")
            stopped = await event("ptz_stopped")
            self.assertEqual(stopped["movement"], "manual")
            self.assertEqual(stopped["presence"], "not_detected")
            self.assertEqual((await get_image(stopped["frame"]["id"], request)).body, b"\x01")
            self.state.clear_frame()
            self.state.publish(b"\xff")  # New connection, not a change from the previous view
            await asyncio.sleep(.06)
            self.assertTrue(audio.session.events.empty())
            controller.reserve(object(), "goto")
            await controller.finish(self.state.host, stopped=True)
            self.state.publish(b"\xff")
            self.assertFalse(self.state.stopped_views)
        finally:
            await stream.aclose()
            await audio.close()

    async def test_people_changed_reports_percentage_below_motion_threshold(self):
        checked = asyncio.Event()
        loop = asyncio.get_running_loop()

        def gray(jpeg):
            image = np.zeros(144, dtype=np.uint8)
            image[0] = jpeg[0]
            return image

        def identify(image, face):
            loop.call_soon_threadsafe(checked.set)
            return np.eye(128, dtype=np.float32)[0 if face[0] == 0 else 1]

        self.vision.gray = gray
        self.vision.scan = Mock(return_value=((None, [(0, 0, 60, 60), (100, 0, 60, 60)]), "detected", ()))
        self.state.position = Sample.now(dict(pan_steps=2020, tilt_steps=891))
        self.vision.face_feature = identify
        self.vision.face = SimpleNamespace(fingerprint="model")
        audio = Audio(self.state, {}, "camera")
        audio.vision = self.vision
        app = FastAPI()
        audio.attach(app)
        connect = next(route.endpoint for route in app.routes if route.path == "/session")
        response = await connect(SimpleNamespace(), motion=True)
        stream = response.body_iterator
        try:
            await anext(stream)
            self.state.publish(b"\x01")
            await asyncio.wait_for(checked.wait(), 1)
            await asyncio.sleep(.09)
            checked.clear()
            self.state.publish(b"\xff")
            await asyncio.wait_for(checked.wait(), 1)
            await asyncio.sleep(1.02)
            self.state.publish(b"\x01")
            event_type, payload, *_ = (await asyncio.wait_for(anext(stream), 2)).splitlines()
            self.assertEqual(event_type, "event: scene_changed")
            data = json.loads(payload.removeprefix("data: "))
            self.assertIs(data["motion_detected"], False)
            self.assertIs(data["people_changed"], True)
            self.assertEqual(data["before"]["id"], self.state.frame_id - 1)
            self.assertNotIn("changed_fraction", data)
            self.assertIs(type(data["changed_percent"]), int)
            self.assertEqual(data["changed_percent"], 1)
            first_id, = data["added_face_ids"]
            self.assertEqual(first_id, "000001")
            self.assertEqual(data["removed_face_ids"], [])
            self.assertEqual(data["face_ids"], [first_id])
            self.assertEqual(data["camera"]["status"], "ok")
            self.assertEqual(data["persons"], [])
            angles = [face.pop("estimated_angles") for face in data["faces"]]
            self.assertLess(angles[0]["pan_degrees"], angles[1]["pan_degrees"])
            self.assertGreater(angles[0]["tilt_degrees"], 0)
            self.assertEqual(data["faces"], [{"track_id": 1, "box": [0, 0, 60, 60], "face_id": first_id},
                                             {"track_id": 2, "box": [100, 0, 60, 60]}])
            self.assertEqual(data["frame"]["id"], self.state.frame_id)

            await asyncio.sleep(.10)
            self.state.publish(b"\xff")
            event_type, payload, *_ = (await asyncio.wait_for(anext(stream), 2)).splitlines()
            self.assertEqual(event_type, "event: scene_changed")
            data = json.loads(payload.removeprefix("data: "))
            self.assertEqual(data["changed_percent"], 1)
            second_id, = data["added_face_ids"]
            self.assertEqual(second_id, "000002")
            self.assertEqual(data["face_ids"], sorted([first_id, second_id]))
            self.assertEqual(data["removed_face_ids"], [])
        finally:
            await stream.aclose()
            await audio.close()

    async def test_face_miss_runs_person_model_once_per_frame(self):
        self.vision.face = Mock()
        self.vision.face.faces.return_value = (object(), [])
        self.vision.person = Mock()
        self.vision.person.boxes.return_value = (((20, 40, 180, 200), .8),)
        self.state.publish(b"body")
        first, second = await asyncio.gather(self.vision.observe(), self.vision.observe())
        self.assertEqual(first, second)
        self.assertEqual((first.presence, first.status, first.face_id), ("detected", "not_found", None))
        self.vision.person.boxes.assert_called_once()

    async def test_body_score_depends_on_an_actual_matching_track(self):
        left, right = (0, 0, 180, 192), (420, 0, 180, 192)
        self.vision.face = SimpleNamespace(faces=lambda jpeg: (jpeg, []))
        self.vision.person = Mock()
        latest, available, events = deque(maxlen=1), asyncio.Event(), asyncio.Queue()

        def emit(name, observation, **data):
            events.put_nowait((observation.presence, data["persons"]))

        self.vision.preview_until = float("inf")
        task = asyncio.create_task(self.vision.track_people(emit, latest, available, 0))
        try:
            start = monotonic()
            for i, (box, score, expected) in enumerate([
                    (left, .699, None), (left, .70, 1), (left, .45, 1),
                    (right, .502, None), (right, .70, 2), (right, .502, 2)]):
                self.vision.person.boxes.return_value = ((box, score),)
                self.state.publish(b"image")
                frame = replace(self.state.frame, received=start + i * .5)
                latest.append((frame, 20, True, frame, True))
                available.set()
                presence, persons = await asyncio.wait_for(events.get(), 2)
                self.assertEqual(presence, "detected" if expected else "not_detected")
                self.assertEqual([r["track_id"] for r in persons], [expected] if expected else [])
                preview = self.vision.preview[2]["persons"]
                self.assertEqual([r["track_id"] for r in preview], [expected] if expected else [])
                # The same cached frame has no tracking context for an independent observation.
                self.assertEqual(self.vision.scan(frame)[1], "detected" if score >= .70 else "not_detected")
                self.assertEqual(self.vision.person.boxes.call_count, i + 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def make_track(self):
        tracker = FaceTracker()
        tracker.associate([(0, 0, 80, 80)], 0.)
        self.vision.face = SimpleNamespace(fingerprint="model")
        return tracker, tracker.tracks[0]

    @staticmethod
    def frame_at(now):
        return SimpleNamespace(received=now, status={"frame": {"received_at_utc": f"test-time-{now}"}})

    async def feed(self, tracker, track, samples, start=0.):
        for index, feature in enumerate(samples):
            await self.vision.update_track(tracker, track, feature, self.frame_at(start + .5 * index))

    async def test_body_handoff_preserves_presence_and_rechecks_two_new_frames(self):
        latest, available, events = deque(maxlen=1), asyncio.Event(), asyncio.Queue()
        face_box, body_box = (190, 145, 90, 115), (92, 124, 287, 232)
        self.vision.face = SimpleNamespace(fingerprint="model", faces=lambda jpeg:
                                           (jpeg, [face_box] if jpeg == b"face" else []))
        self.vision.person = SimpleNamespace(boxes=lambda image: [(body_box, .45)])
        self.vision.face_feature = Mock(return_value=np.eye(128, dtype=np.float32)[0])

        def emit(name, result, **data):
            events.put_nowait((name, result, data))

        start = monotonic()
        with patch("ipcam_mcp.visual.monotonic", side_effect=lambda: now):
            task = asyncio.create_task(self.vision.track_people(emit, latest, available, 0))
            try:
                for i in range(13):
                    now = start + .5*i
                    covered = 2 <= i <= 10
                    # First half without a browser, then turn the overlay on.
                    if i == 7:
                        self.vision.preview_until = start + 10
                    self.state.publish(b"body" if covered else b"face")
                    frame = replace(self.state.frame, received=now)
                    latest.append((frame, 20, True, frame, True))
                    available.set()
                    name, result, data = await asyncio.wait_for(events.get(), 2)
                    self.assertEqual(name, "scene_changed")
                    self.assertEqual(data["face_ids"], ["1"] if i else [])
                    self.assertEqual(data["removed_face_ids"], [])
                    self.assertEqual(data["added_face_ids"], ["1"] if i == 1 else [])
                    key = "persons" if covered else "faces"
                    region, = data[key]
                    self.assertEqual(region["track_id"], 1)
                    self.assertEqual(region.get("face_id"), "1" if i else None)
                    self.assertEqual(region.get("inherited", False), 2 <= i <= 11)
                    self.assertEqual(result.face_id, "1" if i in (1, 12) else None)
                    if i >= 7:
                        wire = json.loads(sse(name, {key: data[key]}).splitlines()[1][6:])[key][0]
                        self.assertEqual(wire["face_id"], "000001")
                        wire.pop("estimated_angles")
                        preview = self.vision.preview[2][key][0]
                        self.assertEqual(wire, json.loads(json.dumps(preview)))
                    if i == 11:
                        self.assertEqual(self.vision.face_feature.call_count, 3)
                self.assertEqual(self.vision.face_feature.call_count, 4)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_replaced_person_after_body_track_cannot_merge_identities(self):
        tracker, face = self.make_track()
        a, b = np.eye(128, dtype=np.float32)[:2]
        # Distance .60 would qualify for stationary extension without a break.
        b = .4*a + np.sqrt(.84).astype(np.float32)*b
        await self.feed(tracker, face, [a, a])
        tracker.update_ids(.5)
        tracker.associate([], 1., [(0, 0, 200, 250)])
        tracker.update_ids(1.)
        tracker.associate([face.box], 1.5)
        returned, = tracker.tracks
        self.assertIsNone(returned.feature)
        self.assertIsNone(returned.confirmed)
        self.assertIs(tracker.next_match(1.5)[1], returned)
        await self.feed(tracker, returned, [b], 1.5)
        self.assertEqual(tracker.update_ids(1.5), ([], []))
        self.assertEqual(returned.event_data()["face_id"], "1")
        self.assertIsNone(returned.face_id)
        await self.feed(tracker, returned, [b], 2.)
        self.assertEqual(tracker.update_ids(2.), (["2"], ["1"]))
        self.assertEqual(returned.event_data(), dict(track_id=2, face_id="2", box=face.box))
        with self.vision.identities.transaction() as db:
            self.assertEqual(db.execute("SELECT person_id FROM face_features ORDER BY id").fetchall(), [(1,), (2,)])

    async def test_unresolved_recheck_keeps_id_through_another_cover(self):
        tracker, face = self.make_track()
        a, b = np.eye(128, dtype=np.float32)[:2]
        await self.feed(tracker, face, [a, a])
        tracker.update_ids(.5)
        tracker.associate([], 1., [(0, 0, 200, 250)])
        tracker.associate([face.box], 1.5)
        returned, = tracker.tracks
        await self.feed(tracker, returned, [a, b], 1.5)
        self.assertIsNone(returned.face_id)
        self.assertEqual(returned.event_data(), dict(track_id=1, face_id="1", inherited=True, box=face.box))
        tracker.associate([], 2.5, [(0, 0, 200, 250)])
        self.assertEqual(tracker.update_ids(2.5), ([], []))
        self.assertEqual(tracker.bodies[0].event_data()["face_id"], "1")
        with self.vision.identities.transaction() as db:
            self.assertEqual(db.execute("SELECT person_id FROM face_features").fetchall(), [(1,)])

    async def test_incomplete_recheck_keeps_id_only_while_tracked_and_discards_pre_gap_feature(self):
        tracker, face = self.make_track()
        a = np.eye(128, dtype=np.float32)[0]
        await self.feed(tracker, face, [a, a])
        tracker.update_ids(.5)
        tracker.associate([], 1., [(0, 0, 200, 250)])
        tracker.associate([face.box], 1.5)
        await self.feed(tracker, tracker.tracks[0], [a], 1.5)
        tracker.associate([], 2.)
        tracker.associate([face.box], 2.5)
        returned, = tracker.tracks
        self.assertEqual(returned.event_data()["face_id"], "1")
        self.assertIsNone(returned.feature)
        self.assertIs(tracker.next_match(2.5)[1], returned)
        for now in (3., 3.5, 4., 4.5, 5.):
            tracker.associate([face.box], now)
            self.assertEqual(tracker.update_ids(now), ([], []))
            self.assertEqual(tracker.tracks[0].event_data(), dict(track_id=1, face_id="1", inherited=True, box=face.box))
        tracker.associate([], 5.5)
        tracker.associate([], 6.51, [(0, 0, 200, 250)])
        self.assertNotIn("face_id", tracker.bodies[0].event_data())
        self.assertEqual(tracker.update_ids(6.51), ([], []))
        self.assertEqual(tracker.update_ids(8.), ([], ["1"]))

    async def test_moving_face_keeps_id_through_failed_match_gap_and_body_handoff(self):
        a, b = np.eye(128, dtype=np.float32)[:2]
        moved, body = (21, 0, 80, 80), (0, 0, 200, 250)
        for failure in ("mismatch", "extraction"):
            with self.subTest(failure=failure):
                tracker, face = self.make_track()
                await self.feed(tracker, face, [a, a])
                tracker.update_ids(.5)
                tracker.associate([moved], 1.)
                if failure == "mismatch":
                    await self.feed(tracker, face, [b], 1.)
                else:
                    face.reset_match()
                self.assertEqual(tracker.update_ids(1.), ([], []))
                self.assertIsNone(face.face_id)
                self.assertIsNone(face.confirmed)
                self.assertEqual(face.event_data(), dict(track_id=1, face_id="1", inherited=True, box=moved))
                self.assertIs(tracker.next_match(1.5)[1], face)
                tracker.associate([], 1.5)
                self.assertEqual(tracker.update_ids(1.5), ([], []))
                tracker.associate([], 2., [body])
                self.assertEqual(tracker.update_ids(2.), ([], []))
                self.assertEqual(tracker.bodies[0].event_data(), dict(track_id=1, face_id="1", inherited=True, box=body))
                tracker.associate([moved], 2.5)
                returned, = tracker.tracks
                await self.feed(tracker, returned, [a], 2.5)
                self.assertIsNone(returned.face_id)
                self.assertEqual(returned.event_data(), face.event_data())
                await self.feed(tracker, returned, [a], 3.)
                self.assertEqual(returned.event_data(), dict(track_id=1, face_id="1", box=moved))
        with self.vision.identities.transaction() as db:
            self.assertEqual(db.execute("SELECT person_id FROM face_features").fetchall(), [(1,)])

    async def test_last_bad_embedding_before_cover_does_not_drop_the_body_id(self):
        tracker, face = self.make_track()
        a, b = np.eye(128, dtype=np.float32)[:2]
        await self.feed(tracker, face, [a, a])
        tracker.update_ids(.5)
        tracker.associate([face.box], 1.)
        await self.feed(tracker, face, [b], 1.)
        tracker.update_ids(1.)
        self.assertIsNone(face.face_id)
        tracker.associate([], 1.5, [(0, 0, 200, 250)])
        self.assertEqual(tracker.bodies[0].event_data()["face_id"], "1")

    async def test_pose_is_learned_without_return_and_survives_reentry(self):
        tracker, track = self.make_track()
        a, b = np.eye(128, dtype=np.float32)[:2]
        middle = .8 * a + .6 * b
        profile = .28 * a + .96 * b
        await self.feed(tracker, track, [a, a, middle, profile])
        self.assertEqual(track.face_id, "1")
        with self.vision.identities.transaction() as db:
            rows = db.execute("SELECT person_id, recorded_at FROM face_features ORDER BY id").fetchall()
            self.assertEqual(rows, [(1, "test-time-0.0"), (1, "test-time-1.0"), (1, "test-time-1.5")])
        tracker, track = self.make_track()
        await self.feed(tracker, track, [profile, profile], 2.)
        self.assertEqual(track.face_id, "1")
        self.assertEqual(self.vision.identities.resolve("model", (profile, profile)), ("matched", "1"))

    async def test_same_seat_replacement_does_not_mix_profiles(self):
        tracker, track = self.make_track()
        a, b = np.eye(128, dtype=np.float32)[:2]
        await self.feed(tracker, track, [a, a, b])
        self.assertIsNone(track.face_id)
        await self.feed(tracker, track, [b, a, a], 1.5)
        self.assertEqual(track.face_id, "1")
        self.assertEqual(self.vision.identities.resolve("model", (b, b)), ("matched", "2"))

    async def test_one_way_merge_persists_and_cannot_restore_a_retired_id(self):
        store = self.vision.identities
        a, b, c = np.eye(128, dtype=np.float32)[:3]
        middle = .8*b + .6*a
        store.resolve("model", (a, a))
        store.resolve("model", (b, b))
        tracker, track = self.make_track()
        await self.feed(tracker, track, [b, b, middle])
        self.assertEqual(tracker.update_ids(1.), (["2"], []))
        await self.feed(tracker, track, [a], 1.5)
        self.assertIsNone(track.face_id)
        self.assertEqual(store.resolve("model", (a, a))[1], "1")
        self.assertEqual(store.resolve("model", (b, b))[1], "2")
        await self.feed(tracker, track, [a], 2.)
        self.assertEqual(track.face_id, "1")
        self.assertEqual(tracker.update_ids(2.), (["1"], ["2"]))
        with store.transaction() as db:
            rows = db.execute("SELECT person_id FROM face_features ORDER BY id").fetchall()
            self.assertEqual(rows, [(1,), (1,), (1,)])
        self.assertEqual(type(store)(store.path.parent).resolve("model", (b, b))[1], "1")
        self.assertEqual(store.resolve("model", (c, c))[1], "3")
        tracker.associate([track.box, (200, 0, 80, 80)], 4.)
        await self.feed(tracker, tracker.tracks[1], [b, b], 4.)
        self.assertEqual([t.face_id for t in tracker.tracks], ["1", None])
        self.assertEqual(store.resolve("model", (b, b))[1], "1")

    async def test_stable_position_saves_both_distant_samples_and_reuses_them_after_restart(self):
        a, b, c = np.eye(128, dtype=np.float32)[:3]
        first = .4*a + np.sqrt(.84)*b
        second = .36*a + .7*b + np.sqrt(1-.36**2-.7**2)*c
        first, second = first.astype(np.float32), second.astype(np.float32)
        self.assertTrue(.5 < 1 - a @ first <= .65)
        self.assertTrue(.5 < 1 - a @ second <= .65)
        self.assertTrue(.1 < 1 - first @ second <= .5)
        tracker, track = self.make_track()
        await self.feed(tracker, track, [a, a])
        self.assertEqual(tracker.update_ids(.5), (["1"], []))
        tracker.associate([(4, 3, 80, 80)], 5.5)
        await self.feed(tracker, track, [first], 5.5)
        self.assertEqual(tracker.update_ids(5.5), ([], []))
        await self.feed(tracker, track, [second], 6.)
        self.assertEqual(track.face_id, "1")
        self.assertEqual(tracker.update_ids(6.), ([], []))
        store = type(self.vision.identities)(self.vision.directory)
        with store.transaction() as db:
            rows = db.execute("SELECT person_id, recorded_at, feature FROM face_features ORDER BY id").fetchall()
            self.assertEqual(rows, [(1, "test-time-0.0", a.tobytes()), (1, "test-time-5.5", first.tobytes()),
                                    (1, "test-time-6.0", second.tobytes())])
            self.assertEqual(db.execute("SELECT last_id FROM face_id_sequence").fetchone(), (1,))
        self.assertEqual(store.resolve("model", (first, first)), ("matched", "1"))
        self.assertEqual(store.resolve("model", (second, second)), ("matched", "1"))

    async def test_stable_face_preserves_far_first_observation_and_skips_duplicate(self):
        a, b = np.eye(128, dtype=np.float32)[:2]
        far = .4*a + np.float32(np.sqrt(.84))*b
        tracker, track = self.make_track()
        await self.feed(tracker, track, [a, a, far, far])
        self.assertEqual(track.face_id, "1")
        with self.vision.identities.transaction() as db:
            self.assertEqual(db.execute("SELECT person_id,recorded_at FROM face_features ORDER BY id").fetchall(),
                             [(1, "test-time-0.0"), (1, "test-time-1.0")])

    async def test_unsaved_previous_frame_is_not_a_duplicate_reference(self):
        a, b = np.eye(128, dtype=np.float32)[:2]
        skipped = .92*a + np.float32(np.sqrt(1-.92**2))*b
        novel = .8*a + .6*b
        self.assertLess(1 - skipped @ novel, .10)
        tracker, track = self.make_track()
        await self.feed(tracker, track, [a, a, skipped, novel])
        with self.vision.identities.transaction() as db:
            rows = db.execute("SELECT recorded_at, feature FROM face_features ORDER BY id").fetchall()
            self.assertEqual(rows, [("test-time-0.0", a.tobytes()), ("test-time-1.5", novel.tobytes())])

    async def test_unstable_position_and_unrelated_person_do_not_inherit_id(self):
        a, b, c = np.eye(128, dtype=np.float32)[:3]
        far = .4*a + np.float32(np.sqrt(.84))*b
        tracker, track = self.make_track()
        await self.feed(tracker, track, [a, a])
        tracker.update_ids(.5)
        tracker.associate([(25, 0, 80, 80)], 1.)
        self.assertIs(tracker.tracks[0], track)
        await self.feed(tracker, track, [far, far], 1.)
        self.assertEqual(track.face_id, "2")
        self.assertEqual(tracker.update_ids(1.5), (["2"], ["1"]))
        await self.feed(tracker, track, [c, c], 2.)
        self.assertEqual(track.face_id, "3")
        self.assertEqual(tracker.update_ids(2.5), (["3"], ["2"]))

    async def test_rechecks_after_jump_only_reassign_direct_matches(self):
        a, b, c = np.eye(128, dtype=np.float32)[:3]
        store = self.vision.identities
        store.resolve("model", (a, a))
        store.resolve("model", (b, b))
        near, distant = .8*b + .6*c, .28*b + .96*c
        store.resolve("model", (near, distant))
        tracker, track = self.make_track()
        await self.feed(tracker, track, [a, a])
        tracker.update_ids(.5)
        other = .4*a + np.float32(np.sqrt(.84))*b
        await self.feed(tracker, track, [b], 6.)
        self.assertEqual(tracker.update_ids(6.), ([], []))
        await self.feed(tracker, track, [other], 6.5)
        self.assertEqual(track.face_id, "1")
        self.assertEqual(tracker.update_ids(6.5), ([], []))
        with store.transaction() as db:
            self.assertEqual(db.execute("SELECT person_id FROM face_features ORDER BY id").fetchall(),
                             [(1,), (1,), (1,), (2,)])
        self.assertEqual(store.resolve("model", (distant, distant)), ("matched", "2"))
        self.assertEqual(store.resolve("model", (near, near)), ("matched", "1"))

    async def test_merged_ids_use_numeric_minimum_and_cannot_bypass_a_cosighting(self):
        store = self.vision.identities
        vectors = np.eye(128, dtype=np.float32)
        for v in vectors[:10]:
            store.resolve("model", (v, v))
        a, b, c = vectors[1], vectors[9], vectors[2]
        tracker, track = self.make_track()
        tracker.associate([track.box, (200, 0, 80, 80)], 0.)
        await self.feed(tracker, track, [a, a])
        await self.feed(tracker, tracker.tracks[1], [c, c])
        tracker, track = self.make_track()
        await self.feed(tracker, track, [a, a, .8*a + .6*b, b, b])
        self.assertEqual(store.resolve("model", (b, b)), ("matched", "2"))
        self.assertEqual(store.resolve("model", (b, b), {"2"}), ("ambiguous", None))
        await self.feed(tracker, track, [.8*b + .6*c, c, c], 2.5)
        self.assertEqual(store.resolve("model", (c, c)), ("matched", "3"))
        self.assertEqual(store.resolve("model", (b, b)), ("matched", "2"))

    async def test_occluded_group_reserves_its_id(self):
        store = self.vision.identities
        a, b = np.eye(128, dtype=np.float32)[:2]
        store.resolve("model", (a, a))
        store.resolve("model", (b, b))
        tracker, track = self.make_track()
        await self.feed(tracker, track, [a, a, .8*a + .6*b, b, b])
        self.assertEqual(track.face_id, "1")
        tracker.associate([track.box], 2.)
        tracker.associate([(200, 0, 80, 80)], 2.1)
        await self.feed(tracker, tracker.tracks[0], [a, a], 2.1)
        self.assertIsNone(tracker.tracks[0].face_id)
        self.assertEqual(store.resolve("model", (b, b))[1], "1")

    async def test_stationary_id_change_uses_new_pair_in_both_directions_below_threshold(self):
        a, b, c = np.eye(128, dtype=np.float32)[:3]
        for old, new in ((1, 2), (2, 1)):
            with self.subTest(old=old, new=new), tempfile.TemporaryDirectory() as directory:
                store = type(self.vision.identities)(Path(directory))
                self.vision.identities = store
                before = .8*a + .6*b
                # The extra row matches only the second new observation, never the old pose.
                after = .8*b + .6*c
                extra = c
                self.assertLess(1 - before @ b, .5)
                self.assertGreater(1 - before @ extra, .5)
                with store.transaction() as db:
                    for person, f in ((old, before), (new, b), (3, extra)):
                        store.save(db, "model", person, f, "test")
                tracker, track = self.make_track()
                await self.feed(tracker, track, [before, before, b, after])
                self.assertEqual(track.face_id, "1")
                with store.transaction() as db:
                    self.assertEqual(db.execute("SELECT DISTINCT person_id FROM face_features").fetchall(), [(1,)])
                self.assertEqual(store.resolve("model", (extra, extra)), ("matched", "1"))

    async def test_stable_jump_updates_all_nearby_ids_even_when_new_frames_are_duplicates(self):
        a, b, c, d = np.eye(128, dtype=np.float32)[:4]
        observed = .4*a + np.float32(np.sqrt(.84))*b
        near = .6*observed + .8*c
        far = .8*near + .6*d
        self.assertGreater(1 - observed @ far, .5)
        self.assertLess(1 - near @ far, .5)
        store = self.vision.identities
        with store.transaction() as db:
            for key, f in ((1, a), (2, observed), (3, near), (3, far)):
                store.save(db, "model", key, f, "t")
        tracker, track = self.make_track()
        await self.feed(tracker, track, [a, a, observed, observed])
        self.assertEqual(track.face_id, "1")
        with store.transaction() as db:
            self.assertEqual(db.execute("SELECT person_id FROM face_features ORDER BY id").fetchall(),
                             [(1,), (1,), (1,), (3,)])

    async def test_interruption_cancels_unconfirmed_merge(self):
        store = self.vision.identities
        a, b = np.eye(128, dtype=np.float32)[:2]
        store.resolve("model", (a, a))
        store.resolve("model", (b, b))
        for mode in ("gap", "other", "small", "lost"):
            with self.subTest(mode=mode):
                tracker, track = self.make_track()
                await self.feed(tracker, track, [a, a, .8*a + .6*b, b])
                self.assertTrue(track.direct_match)
                if mode == "other":
                    tracker.associate([track.box, (200, 0, 80, 80)], 1.6)
                    tracker.associate([track.box], 1.7)
                elif mode == "small":
                    tracker.associate([(0, 0, 47, 80)], 1.6)
                    tracker.associate([(0, 0, 80, 80)], 1.7)
                elif mode == "lost":
                    tracker.associate([], 1.6)
                    tracker.associate([(0, 0, 80, 80)], 1.7)
                    track = tracker.tracks[0]
                await self.feed(tracker, track, [b, b], 10. if mode == "gap" else 2.)
                self.assertEqual(track.face_id, "2")
                self.assertEqual(store.resolve("model", (b, b))[1], "2")

    async def test_ambiguous_face_does_not_starve_another_new_face(self):
        a, b, c = np.eye(128, dtype=np.float32)[:3]
        store = self.vision.identities
        for f in [a, b]:
            store.resolve("model", (f, f))
        tracker, track = self.make_track()
        tracker.associate([track.box, (200, 0, 80, 80)], 0.)
        for step in range(4):
            now = .5 * step
            idx, selected = tracker.next_match(now)
            await self.feed(tracker, selected, [(a+b)/np.sqrt(2) if idx == 0 else c], now)
        self.assertEqual([t.face_id for t in tracker.tracks], [None, "3"])

    async def test_motion_events_distinguish_inherited_ids_from_verified_matches(self):
        latest, available, events = deque(maxlen=1), asyncio.Event(), asyncio.Queue()
        people = []
        a, b = np.eye(128, dtype=np.float32)[:2]
        self.vision.face = SimpleNamespace(fingerprint="model")
        self.vision.scan_faces = lambda frame: (frame.jpeg, [(0, 0, 80, 80)])
        self.vision.face_feature = lambda jpeg, box: a if jpeg == b"A" else b

        def emit(name, result, **data):
            events.put_nowait((name, result, data))

        start = monotonic()
        with patch("ipcam_mcp.visual.monotonic", side_effect=lambda: now):
            task = asyncio.create_task(self.vision.track_people(emit, latest, available, 0))
            try:
                cases = [(0., b"A", None, 1), (.5, b"A", "1", 1), (.7, b"B", None, 1),
                         (1.1, b"B", None, 1), (1.7, b"B", "2", 2),
                         (6., b"A", None, 3), (6.6, b"A", "1", 1)]
                for dt, jpeg, expected, number in cases:
                    now = start + dt
                    self.state.publish(jpeg)
                    frame = replace(self.state.frame, received=now)
                    latest.append((frame, 20, True, frame, True))
                    available.set()
                    name, result, data = await asyncio.wait_for(events.get(), 2)
                    self.assertEqual(name, "scene_changed")
                    self.assertTrue(events.empty())
                    self.assertIs(data["motion_detected"], True)
                    self.assertIs(data["people_changed"], bool(data["added_face_ids"] or data["removed_face_ids"]))
                    face, = data["faces"]
                    if data["people_changed"]:
                        people.append((result.face_id, face["track_id"]))
                    self.assertEqual(result.face_id, expected)
                    inherited = dt in (.7, 1.1)
                    self.assertEqual(face.get("inherited", False), inherited)
                    self.assertEqual((face.get("face_id"), face["track_id"]), ("1" if inherited else expected, number))
                self.assertEqual([entry for entry in people if entry[0]], [("1", 1), ("2", 2), ("1", 1)])

                # A detector failure must not announce a departure. A later empty
                # view can announce it even if no pixels changed in that interval.
                self.vision.scan_faces = lambda frame: None
                self.vision.scan = Mock(return_value=(None, "unavailable", ()))
                now = start + 7.
                self.state.publish(b"failed")
                failed = replace(self.state.frame, received=now)
                latest.append((failed, 10, True, frame, True))
                available.set()
                name, result, data = await asyncio.wait_for(events.get(), 2)
                self.assertEqual((name, result.status), ("scene_changed", "unavailable"))
                self.assertEqual(data["face_ids"], ["1"])
                self.assertIs(data["motion_detected"], True)
                self.assertIs(data["people_changed"], False)

                self.vision.scan_faces = lambda frame: (None, [])
                self.vision.scan.return_value = ((None, []), "not_detected", ())
                now = start + 10.
                self.state.publish(b"empty")
                latest.append((replace(self.state.frame, received=now), 0, True, failed, False))
                available.set()
                name, result, data = await asyncio.wait_for(events.get(), 2)
                self.assertEqual((name, result.status), ("scene_changed", "not_found"))
                self.assertIs(data["motion_detected"], False)
                self.assertIs(data["people_changed"], True)
                self.assertEqual(data["changed_percent"], 0)
                self.assertEqual(data["removed_face_ids"], ["1"])
                self.assertEqual(data["face_ids"], [])
                self.assertTrue(events.empty())
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_sparse_observations_allow_pair_matching_but_never_link_poses(self):
        tracker, track = self.make_track()
        a, b = np.eye(128, dtype=np.float32)[:2]
        for now in [0., 60.]:
            await self.feed(tracker, track, [a], now)
        self.assertEqual(track.face_id, "1")
        await self.feed(tracker, track, [.8*a + .6*b], 120.)
        self.assertFalse(track.direct_match)

    async def test_monitor_starts_with_current_frame_after_an_old_stop(self):
        self.state.publish(b"old")
        self.state.settled_frames = [replace(self.state.frame, received=monotonic()-3600)]
        self.state.publish(b"current")
        scanned = asyncio.get_running_loop().create_future()
        async def run_model(operation, frame):
            if not scanned.done():
                scanned.set_result(frame.jpeg)
            return (None, []), "not_detected"
        self.vision.run_model = run_model
        monitor = asyncio.create_task(self.vision.monitor(Mock()))
        try:
            self.assertEqual(await asyncio.wait_for(scanned, 1), b"current")
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)

    async def test_reacquired_track_requires_a_matching_feature(self):
        tracker = FaceTracker()
        box = (0, 0, 80, 80)
        first, other = np.eye(128, dtype=np.float32)[:2]
        self.vision.face = SimpleNamespace(fingerprint="model")
        tracker.associate([box], 0.)
        track = tracker.tracks[0]
        for now in (0., .5):
            await self.vision.update_track(tracker, track, first, self.frame_at(now))
        self.assertEqual(tracker.update_ids(.5), (["1"], []))
        tracker.associate([], 1.)
        tracker.associate([box], 1.5)
        self.assertIs(tracker.tracks[0], track)
        self.assertTrue(track.reacquired)
        self.assertEqual(track.event_data(), dict(track_id=1, face_id="1", box=box, inherited=True))
        await self.vision.update_track(tracker, track, other, self.frame_at(1.5))
        self.assertIsNone(track.face_id)
        await self.vision.update_track(tracker, track, other, self.frame_at(2.))
        self.assertEqual(track.face_id, "2")

    async def test_image_sampling_keeps_latest_frame_during_slow_inference(self):
        sampled = asyncio.Queue()
        scanned = asyncio.Queue()
        release = asyncio.Event()

        class ObservedQueue(deque):
            def append(self, value):
                super().append(value)
                # Release inference only once the sample is actually queued for it.
                if self.maxlen == 1:
                    sampled.put_nowait(value[0].jpeg)

        queues = patch("ipcam_mcp.visual.deque", ObservedQueue)
        queues.start()
        self.addCleanup(queues.stop)

        async def run_model(operation, *args):
            if operation == self.vision.scan_faces:
                scanned.put_nowait(args[0].jpeg)
                await release.wait()
                return None, []
            return (None, []), "not_detected", ()

        self.vision.run_model = run_model
        emit = Mock()
        monitor = asyncio.create_task(self.vision.monitor(emit))
        try:
            self.state.publish(b"\x01")
            self.assertEqual(await asyncio.wait_for(sampled.get(), 1), b"\x01")
            self.assertEqual(await asyncio.wait_for(scanned.get(), 1), b"\x01")
            self.state.publish(b"\x80")
            self.assertEqual(await asyncio.wait_for(sampled.get(), 1), b"\x80")
            self.state.publish(b"\xff")
            self.assertEqual(await asyncio.wait_for(sampled.get(), 1), b"\xff")
            release.set()
            self.assertEqual(await asyncio.wait_for(scanned.get(), 1), b"\xff")
            self.assertEqual(emit.call_args.args[0], "scene_changed")
            self.assertEqual(emit.call_args.kwargs["before"].jpeg, b"\x80")
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)

    def test_event_images_evict_by_size_and_expiry(self):
        cache = EventImages()
        for _ in range(9):
            self.state.publish(b"\0" * 1024 * 1024)
            cache.remember(self.state.frame)
        self.assertIsNone(cache.get(1))
        self.assertIsNotNone(cache.get(9))
        cache.evict(monotonic() + 31)
        self.assertEqual(cache.size, 0)


class FaceTrackerTest(unittest.TestCase):
    def test_low_score_body_requires_unique_unclaimed_track(self):
        tracker = FaceTracker()
        body = (80, 0, 240, 240)
        tracker.associate([], 0., [body])
        tracker.associate([], .5, [body], continuing=[(0, 0, 200, 240)])
        self.assertEqual([t.track_id for t in tracker.bodies], [1])
        tracker.associate([], 1., continuing=[(0, 0, 200, 240), (200, 0, 200, 240)])
        self.assertEqual(tracker.bodies, [])
        tracker.associate([], 2.1, continuing=[body])
        self.assertEqual(tracker.bodies, [])

    def test_body_handoff_requires_unique_recent_correspondence(self):
        left, right = (10, 10, 60, 60), (180, 10, 60, 60)
        wide = (0, 0, 300, 250)
        for faces, bodies, now in (([left, right], [wide], .5), ([left], [wide, (0, 0, 110, 190)], .5),
                                   ([left], [wide], 1.51), ([right], [(0, 0, 110, 190)], .5)):
            with self.subTest(faces=faces, bodies=bodies, now=now):
                tracker = FaceTracker()
                tracker.associate(faces, 0.)
                tracker.tracks[0].face_id = "1"
                tracker.update_ids(0.)
                tracker.associate([], now, bodies)
                for track in tracker.bodies:
                    self.assertNotEqual(track.track_id, 1)
                    self.assertNotIn("face_id", track.event_data())

    def test_body_loses_provisional_id_when_face_is_confirmed_elsewhere(self):
        tracker = FaceTracker()
        tracker.associate([(10, 10, 60, 60)], 0.)
        tracker.tracks[0].face_id = "8"
        tracker.update_ids(0.)
        tracker.associate([], .5, [(0, 0, 130, 200)])
        tracker.update_ids(.5)
        tracker.associate([(300, 10, 60, 60)], 1., [(0, 0, 130, 200)])
        tracker.tracks[0].face_id = "8"
        self.assertEqual(tracker.update_ids(1.), ([], []))
        self.assertEqual(tracker.tracks[0].track_id, 1)
        self.assertNotEqual(tracker.bodies[0].track_id, 1)
        self.assertNotIn("face_id", tracker.bodies[0].event_data())

    def test_body_numbers_survive_reordering_and_never_claim_a_face_id(self):
        tracker = FaceTracker()
        left, right = (0, 0, 100, 250), (300, 0, 100, 250)
        tracker.associate([], 0., [left, right])
        self.assertEqual([r.track_id for r in tracker.bodies], [1, 2])
        tracker.associate([], .5, [right, (10, 0, 100, 250)])
        self.assertEqual([r.track_id for r in tracker.bodies], [2, 1])
        self.assertTrue(all("face_id" not in r.event_data() for r in tracker.bodies))
        tracker.associate([(0, 0, 60, 60)], .6)
        self.assertEqual(tracker.tracks[0].track_id, 1)
        tracker.reset_view()
        tracker.associate([], 1., [left])
        self.assertEqual(tracker.bodies[0].track_id, 3)
        tracker.associate([], 3., [left])
        self.assertEqual(tracker.bodies[0].track_id, 4)

    def test_number_survives_absence_and_view_reset_only_in_this_session(self):
        tracker = FaceTracker()
        box = (0, 0, 80, 80)
        tracker.associate([(200, 0, 80, 80), box], 0.)
        original = tracker.tracks[1]
        original.face_id = "42"
        tracker.update_ids(0.)
        tracker.associate([], 4.)
        self.assertEqual(tracker.update_ids(4.), ([], ["42"]))
        for now in (5., 6.):
            tracker.associate([box], now)
            current = tracker.tracks[0]
            self.assertIsNot(current, original)
            self.assertIsNone(current.face_id)
            self.assertNotEqual(current.track_id, 2)
            current.face_id = "42"
            tracker.update_ids(now)
            self.assertEqual(current.track_id, 2)
            tracker.reset_view()
        other = FaceTracker()
        other.associate([box], 7.)
        other.tracks[0].face_id = "42"
        other.update_ids(7.)
        self.assertEqual(other.tracks[0].track_id, 1)

    def test_unconfirmed_face_releases_number_when_person_matches_elsewhere(self):
        tracker = FaceTracker()
        boxes = [(0, 0, 80, 80), (200, 0, 80, 80)]
        tracker.associate(boxes, 0.)
        left, right = tracker.tracks
        left.face_id = "42"
        tracker.update_ids(0.)
        left.reset_match()
        right.face_id = "42"
        self.assertEqual(tracker.update_ids(1.), ([], []))
        self.assertEqual([t.track_id for t in tracker.tracks], [3, 1])
        tracker.associate(boxes, 2.)
        self.assertIs(tracker.tracks[0], left)
        self.assertIs(tracker.tracks[1], right)

    def test_single_face_keeps_its_id_during_the_reported_movements(self):
        moves = (
            ((344, 104, 120, 145), (419, 146, 97, 114), .530),
            ((341, 115, 100, 116), (408, 171, 87, 105), .527),
            ((359, 145, 98, 116), (298, 106, 118, 139), .455),
        )
        for before, after, elapsed in moves:
            with self.subTest(before=before, after=after):
                tracker = FaceTracker()
                tracker.associate([before], 0.)
                old = tracker.tracks[0]
                old.face_id = "1"
                tracker.associate([after], elapsed)
                self.assertIs(tracker.tracks[0], old)
                self.assertEqual(tracker.tracks[0].event_data()["face_id"], "1")

    def test_single_face_fallback_requires_recent_unambiguous_motion(self):
        before = (341, 115, 100, 116)
        after = (408, 171, 87, 105)
        cases = (([after], 1.01), ([after, (10, 10, 70, 70)], .5), ([(560, 171, 87, 105)], .5))
        for boxes, elapsed in cases:
            with self.subTest(boxes=boxes, elapsed=elapsed):
                tracker = FaceTracker()
                tracker.associate([before], 0.)
                tracker.tracks[0].face_id = "1"
                tracker.associate(boxes, elapsed)
                self.assertTrue(all(track.face_id is None for track in tracker.tracks))

    def test_crossing_revalidates_ids_without_notifying_an_exchange(self):
        tracker = FaceTracker()
        tracker.associate([(0, 0, 80, 80), (72, 0, 80, 80)], 0.)
        first, second = tracker.tracks
        first.face_id, second.face_id = "first", "second"
        self.assertEqual(tracker.update_ids(.5), (["first", "second"], []))

        tracker.associate([(32, 0, 80, 80), (40, 0, 80, 80)], 1.)
        self.assertEqual([track.face_id for track in tracker.tracks], [None, None])
        self.assertEqual(tracker.update_ids(1.), ([], []))
        tracker.associate([(0, 0, 80, 80), (72, 0, 80, 80)], 2.)
        left, right = tracker.tracks
        left.face_id, right.face_id = "second", "first"
        self.assertEqual(tracker.update_ids(2.), ([], []))
        self.assertEqual([track.face_id for track in tracker.tracks], ["second", "first"])
        self.assertEqual([track.track_id for track in tracker.tracks], [2, 1])

        tracker.associate([(72, 0, 80, 80)], 2.5)
        self.assertIs(tracker.tracks[0], right)
        self.assertEqual(tracker.update_ids(4.5), ([], []))
        self.assertEqual(tracker.update_ids(5.), ([], ["second"]))
