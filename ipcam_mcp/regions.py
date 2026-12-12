"""Convert detections on a received JPEG to absolute camera directions."""

from math import atan2, cos, degrees, hypot, radians, sin, tan

from .state import DEFAULT_HORIZONTAL_FOV, DEFAULT_VERTICAL_FOV


def bearing(value):
    angle = round((value + 180) % 360 - 180, 1)
    return -180. if angle == 180 else angle


def estimated_angles(camera, size, box):
    if camera["status"] != "ok":
        return None
    width, height = size
    x, y, w, h = box
    left, right = max(0, x), min(width, x + w)
    top, bottom = max(0, y), min(height, y + h)
    if left >= right or top >= bottom:
        return None

    # Pinhole rays (right, up, forward) before rotating by the measured tilt.
    sx = tan(radians(camera["horizontal_fov_degrees"] / 2))
    sy = tan(radians(camera["vertical_fov_degrees"] / 2))
    x0, x1 = ((2 * u / width - 1) * sx for u in (left, right))
    y0, y1 = ((1 - 2 * v / height) * sy for v in (bottom, top))
    pan = camera["pan_degrees"]
    tilt = radians(camera["tilt_degrees"])
    c, s = cos(tilt), sin(tilt)

    def direction(u, v):
        forward = c - v * s
        elevation = degrees(atan2(s + v * c, hypot(u, forward)))
        return degrees(atan2(u, forward)), elevation

    az, el = direction((x0 + x1) / 2, (y0 + y1) / 2)
    # Tilt can reach an extremum on the vertical centreline or along a side.
    points = []
    for u in {x0, x1, min(x1, max(x0, 0.))}:
        points.extend((direction(u, y0), direction(u, y1)))
        if s:
            peak = c * (1 + u*u) / s
            if y0 < peak < y1:
                points.append(direction(u, peak))
    elevations = [e for _, e in points]
    if x0 < 0 < x1 and s and y0 < c / s < y1:
        pan_range = [-180., 180.]
    else:
        # Unwrap around the centre before calculating the two limits.
        offsets = [(a - az + 180) % 360 - 180 for a, _ in points]
        pan_range = [bearing(pan + az + d) for d in (min(offsets), max(offsets))]
    return dict(pan_degrees=bearing(pan + az), tilt_degrees=round(el, 1),
                pan_range_degrees=pan_range,
                tilt_range_degrees=[round(min(elevations), 1), round(max(elevations), 1)])


def event_regions(frame, settings, tracks, bodies, *, motion):
    meta = frame.status["frame"]
    size = meta["width"], meta["height"]
    position = frame.status["position"]
    camera = {key: position[key] for key in ("status", "sampled_at_utc", "pan_degrees", "tilt_degrees")}
    camera.update(horizontal_fov_degrees=getattr(settings, "horizontal_fov_degrees", DEFAULT_HORIZONTAL_FOV),
                  vertical_fov_degrees=getattr(settings, "vertical_fov_degrees", DEFAULT_VERTICAL_FOV))
    def region(track):
        data = track.event_data(checked_at=frame.received if motion else None)
        data["estimated_angles"] = estimated_angles(camera, size, track.box)
        return data

    faces = [region(track) for track in tracks]
    persons = [region(track) for track in bodies]
    # Keep full precision until every region has been projected.
    for key in ("pan_degrees", "tilt_degrees"):
        if camera[key] is not None:
            camera[key] = round(camera[key], 1)
    return dict(camera=camera, faces=faces, persons=persons)
