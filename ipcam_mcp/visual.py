"""Observe a camera view and retain the JPEGs referenced by visual events."""

import asyncio
from collections import OrderedDict, deque
from dataclasses import replace
import logging
from time import monotonic

from .face import FaceModels, FRAME_WAIT, MAX_FRAME_AGE, MIN_FACE_PIXELS, Observation, overlap
from .identities import FaceIdentities
from .regions import event_regions
from .state import DEFAULT_FACE_MATCH_MAX_DISTANCE, DEFAULT_FACE_SAMPLE_MIN_DISTANCE, FACE_FRAME_GAP
from .tracking import FACE_ABSENCE_SECONDS, FaceTracker

LOG = logging.getLogger(__name__)
PERSON_MODEL = "yolox_nano.onnx"
CACHE_SECONDS = 30
CACHE_BYTES = 8 * 1024 * 1024
PEOPLE_CHANGED_FRACTION = 0.005
PEOPLE_RECHECK_SECONDS = 2.0
FACE_MATCHES_PER_SECOND = 2


def frame_id(frame):
    return frame.status["frame"]["id"]


class EventImages:
    def __init__(self):
        self.frames = OrderedDict()
        self.size = 0

    def evict(self, now):
        while self.frames:
            expires, jpeg = next(iter(self.frames.values()))
            if expires > now and self.size <= CACHE_BYTES:
                break
            self.frames.popitem(last=False)
            self.size -= len(jpeg)

    def remember(self, frame):
        now = monotonic()
        identifier = frame_id(frame)
        previous = self.frames.pop(identifier, None)
        if previous is not None:
            self.size -= len(previous[1])
        self.frames[identifier] = (now + CACHE_SECONDS, frame.jpeg)
        self.size += len(frame.jpeg)
        self.evict(now)
        return {**frame.status["frame"], "url": f"/session/frames/{identifier}"}

    def get(self, identifier):
        self.evict(monotonic())
        stored = self.frames.get(identifier)
        return stored[1] if stored is not None else None


class PersonDetector:
    INPUT_SIZE = (320, 192)
    STRIDES = (8, 16, 32)
    TRACK_SCORE = .45
    NEW_SCORE = .70
    MIN_AREA_PERCENT = 15
    MAX_IOU = .45

    def __init__(self, path):
        import cv2

        cv2.setNumThreads(1)
        self.cv = cv2
        self.model = cv2.dnn.readNet(str(path))

    @classmethod
    def decode_boxes(cls, output, size, resized):
        """Return (visible box, score) pairs for new and continuing tracks."""
        import numpy as np

        iw, ih = cls.INPUT_SIZE
        count = sum((iw // stride) * (ih // stride) for stride in cls.STRIDES)
        if output.shape != (1, count, 85):
            raise ValueError(f"Unexpected YOLOX-Nano output shape: {output.shape}")
        width, height = size
        scale_x, scale_y = width / resized[0], height / resized[1]
        candidates = []
        start = 0
        for stride in cls.STRIDES:
            cols, rows = iw // stride, ih // stride
            grid = output[0, start:start + cols * rows]
            start += cols * rows
            # COCO class zero is person. Both probabilities are already sigmoid outputs.
            scores = grid[:, 4] * grid[:, 5]
            for i in np.flatnonzero(scores >= cls.TRACK_SCORE):
                dx, dy, dw, dh = grid[i, :4]
                row, col = divmod(int(i), cols)
                x, y = (col + float(dx)) * stride, (row + float(dy)) * stride
                with np.errstate(over="ignore"):
                    half_w, half_h = (np.exp([dw, dh]) * (stride / 2)).tolist()
                if not np.isfinite([x, y, half_w, half_h, scores[i]]).all():
                    continue
                x0, x1 = max(0, round((x - half_w) * scale_x)), min(width, round((x + half_w) * scale_x))
                y0, y1 = max(0, round((y - half_h) * scale_y)), min(height, round((y + half_h) * scale_y))
                # Padding and portions outside the camera image do not count.
                if (x1 > x0 and y1 > y0
                        and (x1 - x0) * (y1 - y0) * 100 >= width * height * cls.MIN_AREA_PERCENT):
                    candidates.append((scores[i], (x0, y0, x1 - x0, y1 - y0)))

        kept = []
        for score, box in sorted(candidates, key=lambda c: c[0], reverse=True):
            if all(overlap(box, other) <= cls.MAX_IOU for other, _ in kept):
                kept.append((box, score))
        return tuple(kept)

    def boxes(self, frame):
        import numpy as np

        height, width = frame.shape[:2]
        iw, ih = self.INPUT_SIZE
        scale = min(iw / width, ih / height)
        rw, rh = max(1, int(width * scale)), max(1, int(height * scale))
        # YOLOX uses unnormalized BGR and pads only the bottom and right.
        image = np.full((ih, iw, 3), 114, dtype=np.uint8)
        image[:rh, :rw] = self.cv.resize(frame, (rw, rh))
        self.model.setInput(self.cv.dnn.blobFromImage(image))
        return self.decode_boxes(self.model.forward(), (width, height), (rw, rh))


class Vision:
    def __init__(self, state, directory):
        self.state = state
        self.directory = directory
        self.face = None
        self.person = None
        self.worker = asyncio.Lock()
        self.analysis = OrderedDict()
        self.logged = set()
        self.preview_task = None
        self.preview_until = 0.
        self.preview = None
        self.monitoring = False
        sample_min_distance = getattr(state.settings, "face_sample_min_distance", DEFAULT_FACE_SAMPLE_MIN_DISTANCE)
        match_max_distance = getattr(state.settings, "face_match_max_distance", DEFAULT_FACE_MATCH_MAX_DISTANCE)
        self.identities = FaceIdentities(directory, sample_min_distance, match_max_distance)

    def report_error(self, operation, error):
        key = (operation, type(error))
        if key not in self.logged:
            self.logged.add(key)
            LOG.warning("%s unavailable: %s", operation, error)

    async def run_model(self, operation, *args):
        async with self.worker:
            work = asyncio.create_task(asyncio.to_thread(operation, *args))
            try:
                return await asyncio.shield(work)
            except asyncio.CancelledError:
                # OpenCV cannot be interrupted. Keep the worker exclusive until it returns.
                await asyncio.gather(work, return_exceptions=True)
                raise

    @staticmethod
    def decode(jpeg, mode):
        import cv2
        import numpy as np

        frame = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), mode)
        if frame is None:
            raise ValueError("Cannot decode observation image")
        return frame

    def scan(self, frame, *, check_person=True, include_bodies=False):
        identifier = frame_id(frame)
        if identifier not in self.analysis:
            try:
                if self.face is None:
                    import cv2

                    cv2.setNumThreads(1)
                    self.face = FaceModels(self.directory)
                decoded = self.face.faces(frame.jpeg)
            except Exception as error:
                self.report_error("Face detection", error)
                decoded = None
            self.analysis[identifier] = (decoded, None, ())
            if len(self.analysis) > 4:
                self.analysis.popitem(last=False)
        self.analysis.move_to_end(identifier)
        decoded, presence, boxes = self.analysis[identifier]
        if not include_bodies and decoded is not None and decoded[1]:
            return decoded, "detected", ()
        if check_person and presence is None:
            try:
                if self.person is None:
                    self.person = PersonDetector(self.directory / PERSON_MODEL)
                if decoded is None:
                    image = self.decode(frame.jpeg, self.person.cv.IMREAD_COLOR)
                else:
                    image = decoded[0]
                boxes = self.person.boxes(image)
                # A one-shot observation has no prior track. Cache all candidates
                # so the monitor can still use the same inference for continuity.
                presence = "detected" if any(score >= PersonDetector.NEW_SCORE for _, score in boxes) else "not_detected"
            except Exception as error:
                self.report_error("Person detection", error)
                presence = "unavailable"
            self.analysis[identifier] = (decoded, presence, boxes)
        return decoded, presence, boxes

    def other_bodies(self, frame, faces):
        # A face and a second person facing away can share a frame.
        _, _, bodies = self.scan(frame, include_bodies=True)
        centers = [(x + w / 2, y + h / 2) for x, y, w, h in faces]
        return [((x, y, w, h), score) for (x, y, w, h), score in bodies
                if not any(x <= cx <= x + w and y <= cy <= y + h for cx, cy in centers)]

    def match(self, decoded, primary, secondary):
        try:
            second, _, _ = self.scan(secondary, check_person=False)
            if second is None:
                return "unavailable", None
            status, features = self.face.pair_features((decoded, second))
            if features is None:
                return status, None
            timestamps = tuple(frame.status["frame"]["received_at_utc"] for frame in (primary, secondary))
            return self.identities.resolve(self.face.fingerprint, features, recorded_at=timestamps)
        except Exception as error:
            self.report_error("Face comparison", error)
            return "unavailable", None

    def stable(self, view_id):
        return self.state.view_id == view_id and self.state.ptz_state == "idle"

    def ready(self, frame, view_id):
        return (frame is not None and frame.view_id == view_id
                and frame.status["ptz_state"] == "idle" and frame.received >= self.state.settled_at)

    async def wait_frame(self, view_id, *, primary=None, settled=False):
        state = self.state
        gap = primary.received + FACE_FRAME_GAP if primary is not None else 0.
        wait = max(0., state.settled_at - monotonic()) + FRAME_WAIT
        try:
            async with asyncio.timeout(wait):
                while self.stable(view_id):
                    changed = state.frame_changed
                    if settled:
                        index = int(primary is not None)
                        if len(state.settled_frames) > index:
                            return state.settled_frames[index]
                    else:
                        frame = state.current_frame()
                        if (self.ready(frame, view_id) and frame.received >= gap
                                and monotonic() - frame.received <= MAX_FRAME_AGE):
                            return frame
                    await changed.wait()
        except TimeoutError:
            pass
        return None

    async def observe(self, primary=None, *, settled=False):
        view_id = self.state.view_id if primary is None else primary.view_id
        if primary is None:
            primary = await self.wait_frame(view_id, settled=settled)
        if not self.stable(view_id) or not self.ready(primary, view_id):
            return Observation(frame=primary)
        decoded, presence, _ = await self.run_model(self.scan, primary)
        if not self.stable(view_id):
            return Observation(frame=primary)
        result = Observation(presence=presence, frame=primary)
        if decoded is None:
            return result
        faces = decoded[1]
        result = replace(result, face_boxes=tuple(tuple(round(float(value)) for value in face[:4]) for face in faces))
        if not faces:
            return replace(result, status="not_found")
        if len(faces) > 1:
            return replace(result, status="ambiguous")
        if min(faces[0][2:4]) < MIN_FACE_PIXELS:
            return replace(result, status="unknown")
        secondary = await self.wait_frame(view_id, primary=primary, settled=settled)
        if secondary is None:
            return result if self.stable(view_id) else Observation(frame=primary)
        status, face_id = await self.run_model(self.match, decoded, primary, secondary)
        if not self.stable(view_id):
            return Observation(frame=primary)
        return replace(result, status=status, face_id=face_id)

    def gray(self, jpeg):
        import cv2

        image = self.decode(jpeg, cv2.IMREAD_REDUCED_GRAYSCALE_4)
        return cv2.resize(image, (160, 90), interpolation=cv2.INTER_AREA)

    def face_feature(self, image, face):
        try:
            return self.face.embedding(image, face)
        except Exception as error:
            self.report_error("Face feature extraction", error)
            return None

    async def update_track(self, tracker, track, feature, frame):
        try:
            await self.run_model(self.identities.update_track, self.face.fingerprint,
                                 tracker, track, feature, frame.received, frame.status["frame"]["received_at_utc"])
        except Exception as error:
            self.report_error("Face identity database", error)
            track.reset_match()

    @staticmethod
    def people_observation(frame, presence, tracks):
        boxes = tuple(track.box for track in tracks)
        if not boxes:
            return Observation(status="not_found", presence=presence, frame=frame)
        if len(boxes) > 1:
            return Observation(status="ambiguous", presence=presence, face_boxes=boxes, frame=frame)
        face_id = None if tracks[0].reacquired else tracks[0].face_id
        return Observation(status="matched" if face_id else "unknown", face_id=face_id,
                           presence=presence, face_boxes=boxes, frame=frame)

    def emit_scene(self, emit, tracker, observation, *, before, changed_percent, motion, added, removed):
        frame = observation.frame
        if motion and observation.face_id is not None and tracker.tracks[0].checked_at != frame.received:
            observation = replace(observation, status="unknown", face_id=None)
        emit("scene_changed", observation, before=before, changed_percent=changed_percent,
             motion_detected=motion, people_changed=bool(added or removed),
             added_face_ids=added, removed_face_ids=removed, face_ids=sorted(tracker.last_seen),
             **event_regions(frame, self.state.settings, tracker.tracks, tracker.bodies, motion=motion))

    def detections(self):
        # The status endpoint never waits for inference. All browser tabs share one worker.
        now = monotonic()
        self.preview_until = now + 3
        if not self.monitoring and (self.preview_task is None or self.preview_task.done()):
            self.preview_task = asyncio.create_task(self._monitor(None))
        if self.preview is not None:
            view_id, received, data = self.preview
            if self.stable(view_id) and now - received <= 1.5:
                return data
        return None

    def update_preview(self, tracker, frame, motion):
        def region(track):
            data = track.event_data(checked_at=frame.received if motion else None)
            if "face_id" in data:
                data["face_id"] = data["face_id"].zfill(6)
            return data

        meta = frame.status["frame"]
        data = dict(frame_id=meta["id"], width=meta["width"], height=meta["height"],
                    faces=[region(track) for track in tracker.tracks],
                    persons=[region(track) for track in tracker.bodies])
        self.preview = frame.view_id, frame.received, data

    async def track_people(self, emit, latest, available, last_stop_id):
        tracker = FaceTracker()
        view_id = None
        last_observation = None
        match_times = deque()
        max_tracking_gap = max(FACE_ABSENCE_SECONDS, 2 * self.state.settings.motion_interval_seconds)
        while True:
            await available.wait()
            available.clear()
            for kind, frame in self.state.stopped_views.copy():
                if emit is not None and frame_id(frame) > last_stop_id:
                    last_stop_id = frame_id(frame)
                    result = await self.observe(frame, settled=True)
                    emit("ptz_stopped", result, movement=kind)
            if not latest:
                continue
            frame, changed_percent, needs_scan, before, motion = latest.pop()
            if not self.stable(frame.view_id) or not self.ready(frame, frame.view_id):
                continue
            if frame.view_id != view_id:
                view_id = frame.view_id
                tracker.reset_view()
                last_observation = None
            now = frame.received
            preview = now < self.preview_until
            if (not preview and not needs_scan and not tracker.tracks and not tracker.bodies and not tracker.occluded
                    and last_observation is not None and now - last_observation < PEOPLE_RECHECK_SECONDS):
                continue

            decoded = await self.run_model(self.scan_faces, frame)
            if not self.stable(view_id):
                continue
            if last_observation is not None and now - last_observation >= max_tracking_gap:
                tracker.tracks.clear()
            last_observation = now if changed_percent is not None else None
            image, faces = decoded if decoded is not None else (None, [])
            boxes = [tuple(round(float(value)) for value in face[:4]) for face in faces]
            presence, bodies = "detected", ()
            # Track bodies before computing presence changes, even without a browser or motion.
            if not faces:
                _, presence, bodies = await self.run_model(self.scan, frame)
            elif preview or tracker.bodies or tracker.occluded or len(tracker.tracks) > len(boxes):
                bodies = await self.run_model(self.other_bodies, frame, boxes)
            if not self.stable(view_id):
                continue
            new_bodies = [box for box, score in bodies if score >= PersonDetector.NEW_SCORE]
            continuing = [box for box, score in bodies if score < PersonDetector.NEW_SCORE]
            tracker.associate(boxes, now, new_bodies, continuing=continuing)
            if tracker.bodies:
                presence = "detected"
            selected = tracker.next_match(now, verify_motion=motion)
            started = monotonic()
            while match_times and started - match_times[0] >= 1:
                match_times.popleft()
            if selected is not None and len(match_times) < FACE_MATCHES_PER_SECOND:
                index, track = selected
                track.attempted_at = now
                feature = await self.run_model(self.face_feature, image, faces[index])
                match_times.append(monotonic())
                if feature is not None and self.stable(view_id):
                    await self.update_track(tracker, track, feature, frame)
                elif feature is None:
                    track.reset_match()

            if not self.stable(view_id):
                continue
            added, removed = [], []
            if changed_percent is not None and (decoded is not None or tracker.bodies):
                added, removed = tracker.update_ids(now)
            if emit is not None and (motion or added or removed):
                observation = (self.people_observation(frame, presence, tracker.tracks) if decoded is not None
                               else Observation(presence=presence, frame=frame))
                self.emit_scene(emit, tracker, observation, before=before, changed_percent=changed_percent,
                                motion=motion, added=added, removed=removed)
            if preview:
                self.update_preview(tracker, frame, motion)

    def scan_faces(self, frame):
        return self.scan(frame, check_person=False)[0]

    async def stop_preview(self):
        task, self.preview_task = self.preview_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def monitor(self, emit):
        # A motion session owns its tracker and also supplies the live display.
        self.monitoring = True
        try:
            await self.stop_preview()
            self.preview = None
            await self._monitor(emit)
        finally:
            self.monitoring = False
            self.preview = None

    async def _monitor(self, emit):
        import numpy as np

        state = self.state
        settings = state.settings
        view_id = state.view_id
        session_start_id = state.frame_id
        baseline = None
        next_sample = 0.
        latest = deque(maxlen=1)
        available = asyncio.Event()
        async with asyncio.TaskGroup() as group:
            tracking = group.create_task(self.track_people(emit, latest, available, state.frame_id))
            while True:
                if view_id != state.view_id:
                    view_id = state.view_id
                    baseline = None
                    next_sample = 0.
                    latest.clear()
                available.set()  # Also check for pending PTZ stop notifications.
                now = monotonic()
                if emit is None and now >= self.preview_until:
                    tracking.cancel()
                    self.preview = None
                    return
                if now >= next_sample:
                    next_sample = now + (.5 if emit is None else settings.motion_interval_seconds)
                    frame = state.current_frame(now)
                    if self.stable(view_id) and self.ready(frame, view_id):
                        if (baseline is None and state.settled_frames
                                and frame_id(state.settled_frames[0]) > session_start_id):
                            frame = state.settled_frames[0]
                        if baseline is None or frame_id(frame) != frame_id(baseline[0]):
                            try:
                                gray = await asyncio.to_thread(self.gray, frame.jpeg)
                            except Exception as error:
                                self.report_error("Image difference", error)
                                baseline = None
                            else:
                                if self.stable(view_id):
                                    previous, baseline = baseline, (frame, gray)
                                    changed_percent = None
                                    before = None
                                    motion = False
                                    needs_scan = previous is None or bool(latest and latest[-1][2])
                                    if previous is not None:
                                        before, old_gray = previous
                                        difference = np.abs(gray.astype(np.int16) - old_gray)
                                        changed_pixels = int(np.count_nonzero(difference >= settings.motion_pixel_delta))
                                        fraction = changed_pixels / difference.size
                                        changed_percent = (100 * changed_pixels + difference.size // 2) // difference.size
                                        motion = fraction >= settings.motion_changed_fraction
                                        needs_scan = needs_scan or motion or fraction >= PEOPLE_CHANGED_FRACTION
                                    latest.append((frame, changed_percent, needs_scan, before, motion))
                                    available.set()
                await asyncio.sleep(min(0.1, max(0.01, next_sample - monotonic())))
