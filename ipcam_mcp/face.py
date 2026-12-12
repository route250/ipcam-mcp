"""Local face models and VAD-directed camera search."""

import asyncio
from dataclasses import dataclass
from hashlib import sha256
import logging
from pathlib import Path
from time import monotonic

from tools.ipcam_angles import PAN_MAX_STEPS, PAN_STEPS_PER_DEGREE
from .ptz import ControlError, POSITION_TOLERANCE
from .state import Frame

YUNET = "face_detection_yunet_2026may.onnx"
YUNET_FALLBACK = "face_detection_yunet_2023mar.onnx"
SFACE = "face_recognition_sface_2021dec_int8.onnx"
MIN_FACE_PIXELS = 48
MAX_FRAME_AGE = 0.75
FRAME_WAIT = 0.6
SCAN_DEGREES = 60
SCAN_COOLDOWN = 10.0
MOVE_TIMEOUT = 7.0
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Observation:
    status: str = "unavailable"
    face_id: str | None = None
    presence: str = "unavailable"
    face_boxes: tuple[tuple[int, int, int, int], ...] = ()
    frame: Frame | None = None

    def event_data(self):
        data = dict(status=self.status, presence=self.presence, face_boxes=self.face_boxes)
        if self.face_id is not None:
            data["face_id"] = self.face_id
        return data


def unit(vector):
    import numpy as np

    vector = np.asarray(vector, dtype=np.float32).reshape(-1)
    norm = np.linalg.norm(vector)
    if vector.size != 128 or not np.isfinite(norm) or not norm:
        raise ValueError("Invalid face feature vector")
    return vector / norm


def overlap(a, b):
    ax, ay, aw, ah = a[:4]
    bx, by, bw, bh = b[:4]
    shared = max(0, min(ax + aw, bx + bw) - max(ax, bx)) * max(0, min(ay + ah, by + bh) - max(ay, by))
    union = aw * ah + bw * bh - shared
    return shared / union if union > 0 else 0.


class FaceModels:
    def __init__(self, directory):
        import cv2

        self.cv = cv2
        self.directory = Path(directory)
        model = self.directory / YUNET
        if not model.is_file():
            model = self.directory / YUNET_FALLBACK
        self.detector = cv2.FaceDetectorYN.create(str(model), "", (320, 192), 0.85, 0.3, 50)
        self.recognizer = None
        self.fingerprint = None

    def faces(self, jpeg):
        import numpy as np

        frame = self.cv.imdecode(np.frombuffer(jpeg, dtype=np.uint8), self.cv.IMREAD_COLOR)
        if frame is None:
            raise ValueError("Cannot decode face image")
        h, w = frame.shape[:2]
        scale = min(1., 320 / w)
        sw, sh = max(1, round(w * scale)), max(1, round(h * scale))
        image = self.cv.resize(frame, (sw, sh), interpolation=self.cv.INTER_AREA) if scale < 1 else frame
        # Align the input shape, but keep the original aspect and coordinates.
        padded = self.cv.copyMakeBorder(image, 0, (-sh) % 32, 0, (-sw) % 32, self.cv.BORDER_CONSTANT)
        self.detector.setInputSize((padded.shape[1], padded.shape[0]))
        _, faces = self.detector.detect(padded)
        hits = []
        if faces is not None:
            for hit in faces:
                if not (0 <= hit[0] + hit[2] / 2 < sw and 0 <= hit[1] + hit[3] / 2 < sh):
                    continue
                hit = hit.copy()
                hit[[0, 2, 4, 6, 8, 10, 12]] *= w / sw
                hit[[1, 3, 5, 7, 9, 11, 13]] *= h / sh
                hits.append(hit)
        return frame, hits

    def load_recognizer(self):
        if self.recognizer is None:
            model = self.directory / SFACE
            digest = sha256(model.read_bytes()).hexdigest()
            self.recognizer = self.cv.FaceRecognizerSF.create(str(model), "")
            self.fingerprint = digest

    def embedding(self, frame, face):
        self.load_recognizer()
        crop = self.recognizer.alignCrop(frame, face)
        return unit(self.recognizer.feature(crop))

    def pair_features(self, decoded):
        if any(len(faces) > 1 for _, faces in decoded):
            return "ambiguous", None
        if all(not faces for _, faces in decoded):
            return "not_found", None
        if any(not faces or min(faces[0][2:4]) < MIN_FACE_PIXELS for _, faces in decoded):
            return "unknown", None
        if overlap(decoded[0][1][0], decoded[1][1][0]) < 0.30:
            return "ambiguous", None
        return "unknown", tuple(self.embedding(frame, faces[0]) for frame, faces in decoded)


class FaceObserver:
    """Use the shared vision engine at the current view and any VAD search stops."""

    def __init__(self, state, vision, controller=None):
        self.state = state
        self.vision = vision
        self.controller = controller
        self.next_search = 0.

    def guard_valid(self, guard, video_id):
        return (guard[0] is not None and self.state.ptz_state == "idle"
                and self.state.video_id == video_id
                and guard == (self.state.host, self.controller.operator_motion_id))

    async def observe_at(self, *, settled=False, guard=None, video_id=None):
        if guard is not None and not self.guard_valid(guard, video_id):
            return Observation()
        result = await self.vision.observe(settled=settled)
        if guard is not None and not self.guard_valid(guard, video_id):
            return Observation(frame=result.frame)
        return result

    @staticmethod
    def should_search(result):
        return result.status == "not_found" and result.presence != "detected"

    async def move(self, pan, guard):
        async with asyncio.timeout(MOVE_TIMEOUT):
            await self.controller.goto(pan, None, steps=True, face_guard=guard)

    async def observe(self, *, allow_search=True):
        if self.controller is None or not allow_search:
            return await self.observe_at()
        guard = (self.state.host, self.controller.operator_motion_id)
        video_id = self.state.video_id
        result = await self.observe_at(guard=guard, video_id=video_id)
        if not self.should_search(result) or monotonic() < self.next_search or not self.guard_valid(guard, video_id):
            return result
        self.next_search = monotonic() + SCAN_COOLDOWN
        moved = retain_pose = cancelled = False
        try:
            async with asyncio.timeout(2):
                origin = (await self.controller.read_steps(guard[0]))["pan_steps"]
            step_delta = round(SCAN_DEGREES * PAN_STEPS_PER_DEGREE)
            for pan in (max(0, origin - step_delta), min(PAN_MAX_STEPS, origin + step_delta)):
                if not self.guard_valid(guard, video_id):
                    return Observation()
                if abs(pan - origin) <= POSITION_TOLERANCE:
                    continue
                moved = True
                await self.move(pan, guard)
                result = await self.observe_at(settled=True, guard=guard, video_id=video_id)
                if not self.should_search(result):
                    retain_pose = result.presence == "detected" and len(result.face_boxes) <= 1
                    break
        except asyncio.CancelledError:
            cancelled = True
            raise
        except (ControlError, TimeoutError) as error:
            LOG.info("Face search interrupted: %s", getattr(error, "code", "timeout"))
            result = Observation()
        finally:
            if moved and not (retain_pose or cancelled):
                if not self.guard_valid(guard, video_id):
                    result = Observation()
                else:
                    try:
                        await self.move(origin, guard)
                    except (ControlError, TimeoutError) as error:
                        LOG.warning("Face search could not restore its origin: %s", getattr(error, "code", "timeout"))
                        result = Observation()
        return result
