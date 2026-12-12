"""Track faces across camera views within one monitoring session."""

from collections import Counter
from dataclasses import dataclass
from math import hypot, inf
from typing import TYPE_CHECKING

from .face import MIN_FACE_PIXELS, overlap
from .state import FACE_FRAME_GAP

if TYPE_CHECKING:
    from numpy import ndarray

MIN_TRACK_OVERLAP = 0.30
STABLE_FACE_OVERLAP = 0.60
FACE_RECHECK_SECONDS = 5.0
FACE_ABSENCE_SECONDS = 3.0
TRACK_OCCLUSION_SECONDS = 1.5
SINGLE_FACE_MOVE_SECONDS = 1.0
SINGLE_FACE_MAX_CENTER_SHIFT = 0.85
SINGLE_FACE_MIN_AREA_RATIO = 0.50


def nearby_face_box(previous, current):
    ax, ay, aw, ah = previous
    bx, by, bw, bh = current
    old_area, new_area = aw * ah, bw * bh
    if overlap(previous, current) == 0 or min(old_area, new_area) < max(old_area, new_area) * SINGLE_FACE_MIN_AREA_RATIO:
        return False
    mean_width, mean_height = (aw + bw) / 2, (ah + bh) / 2
    center_x = bx + bw / 2 - (ax + aw / 2)
    center_y = by + bh / 2 - (ay + ah / 2)
    return hypot(center_x / mean_width, center_y / mean_height) <= SINGLE_FACE_MAX_CENTER_SHIFT


@dataclass(frozen=True)
class ConfirmedFace:
    person_id: int
    feature: "ndarray"
    box: tuple[int, int, int, int]
    checked_at: float


@dataclass
class FaceTrack:
    track_id: int
    box: tuple[int, int, int, int]
    face_id: str | None = None
    feature: "ndarray | None" = None
    checked_at: float = -inf
    seen_at: float = -inf
    reacquired: bool = False
    is_body: bool = False
    # Last verified assignment on this track, independent of matching evidence.
    last_face_id: str | None = None

    recorded_at: str | None = None
    confirmed: ConfirmedFace | None = None
    stable_box: bool = False
    direct_match: bool = False
    attempted_at: float = -inf

    def break_continuity(self):
        self.confirmed = None
        self.stable_box = self.direct_match = False

    def reset_match(self):
        self.break_continuity()
        self.face_id = self.feature = self.recorded_at = None

    def due(self, now):
        return (min(self.box[2:]) >= MIN_FACE_PIXELS
                and (self.reacquired or now - self.checked_at >= FACE_RECHECK_SECONDS
                     or (self.face_id is None and (self.feature is not None or self.last_face_id is not None)
                         and now - self.checked_at >= FACE_FRAME_GAP)))

    def matches(self, box, is_body, now):
        if (is_body or self.is_body) and now - self.seen_at > TRACK_OCCLUSION_SECONDS:
            return False
        if is_body == self.is_body:
            return overlap(box, self.box) >= MIN_TRACK_OVERLAP
        face, body = (self.box, box) if is_body else (box, self.box)
        fx, fy, fw, fh = face
        x, y, w, h = body
        return w * h >= fw * fh and x <= fx + fw / 2 <= x + w and y <= fy + fh / 2 <= y + h

    def transfer(self, box, is_body):
        # Carry the assignment, never an embedding or a witness for a DB merge.
        return FaceTrack(self.track_id, box, is_body=is_body, last_face_id=self.face_id or self.last_face_id)

    def event_data(self, *, checked_at=None):
        data = {"track_id": self.track_id, "box": self.box}
        if (self.face_id is not None and not self.reacquired
                and (checked_at is None or self.checked_at == checked_at)):
            data["face_id"] = self.face_id
        elif self.last_face_id is not None:
            data.update(face_id=self.last_face_id, inherited=True)
        return data


class FaceTracker:
    def __init__(self):
        self.tracks = []
        self.occluded = []
        self.bodies = []
        self.next_id = 1
        self.track_ids_by_face: dict[str, int] = {}
        self.last_seen = {}

    def _new_id(self):
        number = self.next_id
        self.next_id += 1
        return number

    def reset_view(self):
        self.tracks = []
        self.occluded = []
        self.bodies.clear()
        # Give IDs from the previous view the same grace period as occluded faces.
        self.last_seen = dict.fromkeys(self.last_seen)

    def associate(self, boxes, now, bodies=(), *, continuing=()):
        # One assignment across both kinds prevents a single person claiming two tracks.
        available = self.tracks + [track for track in self.occluded + self.bodies
                                   if now - track.seen_at <= TRACK_OCCLUSION_SECONDS]
        regions = [(box, False) for box in boxes] + [(box, True) for box in bodies]
        candidates = [[i for i, track in enumerate(available) if track.matches(box, is_body, now)]
                      for box, is_body in regions]
        if len(self.tracks) == len(available) == len(boxes) == 1 and not candidates[0]:
            track = self.tracks[0]
            if now - track.seen_at <= SINGLE_FACE_MOVE_SECONDS and nearby_face_box(track.box, boxes[0]):
                candidates[0].append(0)
        counts = Counter(i for matches in candidates for i in matches)
        # Lower scores may only continue one unclaimed track. They cannot take
        # a match from a face or a high-score box, or start a new track.
        if continuing:
            possible = [[i for i, track in enumerate(available) if track.matches(box, True, now)]
                        for box in continuing]
            uses = Counter(i for matches in possible for i in matches)
            for box, matches in zip(continuing, possible):
                if len(matches) == 1 and not counts[matches[0]] and uses[matches[0]] == 1:
                    regions.append((box, True))
                    candidates.append(matches)
                    counts[matches[0]] = 1
        visible_count = len(self.tracks)
        self.occluded = [track for i, track in enumerate(available)
                         if (track.face_id is not None or track.is_body or track.last_face_id is not None) and not counts[i]
                         and now - track.seen_at <= TRACK_OCCLUSION_SECONDS]
        self.tracks, self.bodies = [], []
        for (box, is_body), matches in zip(regions, candidates):
            if len(matches) == 1 and counts[matches[0]] == 1:
                track = available[matches[0]]
                # Discard partial samples across a gap or a change of region type.
                resumed = not is_body and matches[0] >= visible_count
                if track.is_body != is_body or (resumed and track.face_id is None):
                    track = track.transfer(box, is_body)
                else:
                    track.box = box
                    track.reacquired = track.reacquired or resumed
            else:
                track = FaceTrack(self._new_id(), box, is_body=is_body)
            track.seen_at = now
            if is_body:
                self.bodies.append(track)
                continue
            if len(regions) != 1 or self.occluded or track.reacquired or min(box[2:]) < MIN_FACE_PIXELS:
                track.break_continuity()
            elif track.confirmed and overlap(track.confirmed.box, box) < STABLE_FACE_OVERLAP:
                track.stable_box = False
            self.tracks.append(track)

    def next_match(self, now, *, verify_motion=False):
        due = ((index, track) for index, track in enumerate(self.tracks)
               if track.due(now) or (verify_motion and track.face_id is not None
                                     and min(track.box[2:]) >= MIN_FACE_PIXELS
                                     and now - track.checked_at >= FACE_FRAME_GAP))
        return min(due, default=None, key=lambda item: item[1].attempted_at)

    def update_ids(self, now):
        previous = set(self.last_seen)
        visible = {t.face_id for t in self.tracks if t.face_id is not None and not t.reacquired}
        for track in self.tracks:
            if track.reacquired:
                continue
            if track.face_id is not None:
                if track.face_id not in self.track_ids_by_face:
                    # A different person can take over an existing box.
                    if track.track_id in self.track_ids_by_face.values():
                        track.track_id = self._new_id()
                    self.track_ids_by_face[track.face_id] = track.track_id
                track.track_id = self.track_ids_by_face[track.face_id]
                # A single track changing ID is a replacement, not two simultaneous faces.
                if track.last_face_id not in visible:
                    self.last_seen.pop(track.last_face_id, None)
                track.last_face_id = track.face_id
        # A pending recheck may still hold a number reclaimed by a match elsewhere.
        claimed = {self.track_ids_by_face[face_id] for face_id in visible}
        for track in self.tracks + self.occluded + self.bodies:
            if (track.face_id is None or track.reacquired) and track.track_id in claimed:
                track.track_id = self._new_id()
                track.last_face_id = None
                if track.reacquired:
                    track.reset_match()
                    track.reacquired = False
        for track in self.tracks + self.bodies:
            if track.last_face_id is not None:
                self.last_seen[track.last_face_id] = now
        self.last_seen = {face_id: now if seen is None else seen for face_id, seen in self.last_seen.items()
                          if seen is None or now - seen < FACE_ABSENCE_SECONDS}
        current = set(self.last_seen)
        return sorted(current - previous), sorted(previous - current)
