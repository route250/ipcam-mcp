"""Match each face against the current person ID of its nearest sample."""

from contextlib import closing, contextmanager
from itertools import combinations
import os
import sqlite3

import numpy as np

from .state import DEFAULT_FACE_MATCH_MAX_DISTANCE, DEFAULT_FACE_SAMPLE_MIN_DISTANCE, FACE_FRAME_GAP, utc_now
from .tracking import ConfirmedFace, FACE_RECHECK_SECONDS, TRACK_OCCLUSION_SECONDS

IDENTITIES = "identities.sqlite3"
MAX_FEATURE_GAP = FACE_RECHECK_SECONDS + TRACK_OCCLUSION_SECONDS
STABLE_DISTANCE_ALLOWANCE = .15
STABLE_DISTANCE_LIMIT = .65


class Samples:
    """One model's normalized float32 vectors in a single matrix for exact search."""

    def __init__(self, db, model):
        rows = db.execute("SELECT person_id, feature FROM face_features WHERE model=? ORDER BY id",
                          (model,)).fetchall()
        self.ids = [person for person, _ in rows]
        self.matrix = np.frombuffer(b"".join(raw for _, raw in rows), dtype="<f4").reshape(-1, 128)

    def nearest(self, feature, preferred=None):
        if not self.ids:
            return None, -np.inf
        scores = np.einsum("ij,j->i", self.matrix, feature)
        best = scores.max()
        winners = {self.ids[i] for i in np.flatnonzero(scores == best)}
        if preferred in winners:
            return preferred, best
        return (winners.pop() if len(winners) == 1 else None), best

    def matches_person(self, person, features, threshold):
        rows = self.matrix[np.asarray(self.ids) == person]
        return any(np.any(np.einsum("ij,j->i", rows, feature) >= threshold) for feature in features)


class FaceIdentities:
    def __init__(self, directory, sample_min_distance=DEFAULT_FACE_SAMPLE_MIN_DISTANCE,
                 match_max_distance=DEFAULT_FACE_MATCH_MAX_DISTANCE):
        self.path = directory / IDENTITIES
        self.duplicate_score = np.float32(1 - sample_min_distance)
        self.match_score = np.float32(1 - match_max_distance)
        stable_distance = min(match_max_distance + STABLE_DISTANCE_ALLOWANCE, STABLE_DISTANCE_LIMIT)
        self.stable_score = min(self.match_score, np.float32(1 - stable_distance))

    @contextmanager
    def transaction(self):
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identities'").fetchone():
                raise ValueError("Legacy identities.sqlite3 detected. Start with an empty face database.")
            db.execute("CREATE TABLE IF NOT EXISTS face_features (id INTEGER PRIMARY KEY, model TEXT NOT NULL, "
                       "feature BLOB NOT NULL CHECK(length(feature)=512), recorded_at TEXT NOT NULL, "
                       "person_id INTEGER NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS features_by_model ON face_features(model)")
            db.execute("CREATE TABLE IF NOT EXISTS face_id_sequence (id INTEGER PRIMARY KEY CHECK (id = 1), "
                       "last_id INTEGER NOT NULL)")
            if not db.execute("SELECT 1 FROM face_id_sequence WHERE id=1").fetchone():
                db.execute("INSERT INTO face_id_sequence SELECT 1,coalesce(max(person_id),0) FROM face_features")
            db.execute("CREATE TABLE IF NOT EXISTS separate_faces (model TEXT, a INTEGER, b INTEGER, "
                       "PRIMARY KEY(model,a,b))")
            if any(row[1] == "original_person_id" for row in db.execute("PRAGMA table_info(face_features)")):
                # Keep the assigned IDs and allocation counter. Never replay earlier groupings.
                db.execute("ALTER TABLE face_features DROP COLUMN original_person_id")
                db.execute("DROP TABLE IF EXISTS face_links")
            yield db

    @staticmethod
    def save(db, model, key, feature, timestamp):
        db.execute("INSERT INTO face_features (model,feature,recorded_at,person_id) VALUES (?,?,?,?)",
                   (model, feature.astype("<f4", copy=False).tobytes(), timestamp, key))

    def reassign_nearby(self, db, model, target, observations):
        """Update direct neighbours across all current IDs, using a fixed set of observations."""
        if not db.execute("SELECT 1 FROM face_features WHERE model=? AND person_id=?",
                          (model, target)).fetchone():
            return 0
        seeds = np.stack(observations)
        selected = {}
        for row, person, raw in db.execute("SELECT id,person_id,feature FROM face_features "
                                           "WHERE model=? AND person_id<>?", (model, target)):
            scores = np.einsum("ij,j->i", seeds, np.frombuffer(raw, dtype="<f4"))
            if np.any(scores >= self.match_score):
                selected.setdefault(person, []).append(row)
        # Two IDs observed together cannot be assigned to one person, even indirectly.
        separate = set(db.execute("SELECT a,b FROM separate_faces WHERE model=?", (model,)))
        candidates = {target, *selected}
        blocked = {k for a, b in separate if a in candidates and b in candidates for k in (a, b)}
        count = 0
        for source, rows in selected.items():
            if source in blocked:
                continue
            db.executemany("UPDATE face_features SET person_id=? WHERE id=?", ((target, row) for row in rows))
            count += len(rows)
            for a, b in separate:
                if source in (a, b):
                    other = b if a == source else a
                    db.execute("INSERT OR IGNORE INTO separate_faces VALUES (?,?,?)",
                               (model, *sorted((other, target))))
            if not db.execute("SELECT 1 FROM face_features WHERE model=? AND person_id=?",
                              (model, source)).fetchone():
                db.execute("DELETE FROM separate_faces WHERE model=? AND (a=? OR b=?)", (model, source, source))
        return count

    def stable_match(self, db, model, samples, stable_id, features, candidates):
        if stable_id is None or not samples.matches_person(stable_id, features, self.stable_score):
            return False
        for candidate, score in candidates:
            if candidate is None or candidate == stable_id or score < self.match_score:
                continue
            if db.execute("SELECT 1 FROM separate_faces WHERE model=? AND a=? AND b=?",
                          (model, *sorted((stable_id, candidate)))).fetchone():
                return False
        return True

    def resolve_pair(self, db, model, samples, features, timestamps, occupied, *, strict=False, stable_id=None):
        first, second = features
        similarity = first @ second
        if similarity < self.match_score:
            return None
        a, score_a = samples.nearest(first)
        b, score_b = samples.nearest(second)
        # With an uninterrupted stationary face, a consistent pair can extend the
        # person's samples even when neither observation passes the normal threshold.
        agreed = a is not None and a == b and min(score_a, score_b) >= self.match_score
        if (not agreed and stable_id not in occupied
                and self.stable_match(db, model, samples, stable_id, features, ((a, score_a), (b, score_b)))):
            a = stable_id
        elif score_a < self.match_score and score_b < self.match_score:
            a, = db.execute("UPDATE face_id_sequence SET last_id=last_id+1 WHERE id=1 RETURNING last_id").fetchone()
        elif a is None or score_a < self.match_score or a in occupied:
            return None
        elif score_b < self.match_score:
            # A newly inserted first sample can qualify the second, except during a transition.
            if strict or score_a >= self.duplicate_score:
                return None
        elif a != b:
            return None
        if score_a < self.duplicate_score:
            self.save(db, model, a, first, timestamps[0])
            # Only a persisted first observation participates in duplicate filtering.
            score_b = max(score_b, similarity)
        if score_b < self.duplicate_score:
            self.save(db, model, a, second, timestamps[1])
        return a

    def resolve(self, fingerprint, features, occupied=(), *, recorded_at=None):
        if features[0] @ features[1] < self.match_score:
            return "ambiguous", None
        with self.transaction() as db:
            samples = Samples(db, fingerprint)
            key = self.resolve_pair(db, fingerprint, samples, features, recorded_at or (utc_now(),) * 2,
                                    {int(k) for k in occupied})
            return ("matched", str(key)) if key is not None else ("ambiguous", None)

    def reconcile(self, db, model, samples, track, key, pair):
        confirmed = track.confirmed
        if confirmed is None or key is None or key not in samples.ids:
            return key
        old = confirmed.person_id
        jump = track.stable_box and confirmed.feature @ pair[0] <= self.match_score
        if old == key:
            if jump:
                self.reassign_nearby(db, model, old, pair)
            return key
        if not track.direct_match and not (track.stable_box and samples.matches_person(old, pair, self.stable_score)):
            return key
        target = min(old, key)
        # A stationary ID change searches both new observations regardless of the
        # transition distance. Include the last confirmed sample if its ID retires.
        seeds = pair if target == old or track.stable_box else ()
        if target != old:
            seeds += (confirmed.feature,)
        self.reassign_nearby(db, model, target, seeds)
        # If a co-sighting blocked the transition, keep the actual confirmed winner.
        return Samples(db, model).nearest(pair[-1], preferred=key)[0]

    def update_track(self, model, tracker, track, feature, now, recorded_at):
        previous, previous_time = track.feature, track.recorded_at
        elapsed = now - track.checked_at
        if elapsed < FACE_FRAME_GAP:
            return
        others = [other for other in tracker.tracks if other is not track] + tracker.occluded
        if others or tracker.bodies or track.reacquired or (track.confirmed and now - track.confirmed.checked_at > MAX_FEATURE_GAP):
            track.break_continuity()
        track.reacquired = False
        track.feature, track.recorded_at = feature, recorded_at
        track.checked_at = track.attempted_at = now
        if elapsed > MAX_FEATURE_GAP:
            track.face_id = None
        similarity = previous @ feature if previous is not None else -np.inf
        if similarity < self.match_score or (track.face_id and track.stable_box and similarity == self.match_score):
            track.face_id = None
            track.direct_match = False
            if not track.stable_box:
                track.break_continuity()
            return

        occupied = {int(t.face_id) for t in others if t.face_id is not None}
        with self.transaction() as db:
            samples = Samples(db, model)
            if track.face_id is None:
                pair = (previous, feature)
                stable_id = track.confirmed.person_id if track.confirmed and track.stable_box else None
                key = self.resolve_pair(db, model, samples, pair, (previous_time, recorded_at), occupied,
                                        strict=track.last_face_id is not None or bool(others) or track.confirmed is not None,
                                        stable_id=stable_id)
                key = self.reconcile(db, model, samples, track, key, pair)
                track.direct_match = False
            else:
                old = int(track.face_id)
                key, score = samples.nearest(feature, preferred=old if not others else None)
                if score < self.match_score or key in occupied:
                    key = None
                track.direct_match = key is not None and key != old
                if key != old:
                    key = None
                elif score < self.duplicate_score:
                    self.save(db, model, key, feature, recorded_at)
            track.face_id = str(key) if key is not None else None
            if not others and not tracker.bodies and key is not None:
                track.confirmed = ConfirmedFace(key, feature, track.box, now)
                track.stable_box = True
            visible = {int(t.face_id) for t in tracker.tracks if t.face_id is not None and not t.reacquired}
            for a, b in combinations(sorted(visible), 2):
                db.execute("INSERT OR IGNORE INTO separate_faces VALUES (?,?,?)", (model, a, b))
