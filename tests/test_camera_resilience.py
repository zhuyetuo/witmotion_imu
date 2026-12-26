import time
import numpy as np
import pytest
import imu_camera_sync_multicam as m


class FakeCap:
    def __init__(self, frames_script, w=1280, h=720, opened=True):
        """frames_script: list of bools (True -> valid frame, False -> fail); repeats last element."""
        self.script = list(frames_script)
        self.idx = 0
        self.w = w
        self.h = h
        self._opened = opened
        self.released = False
        self._frame = np.full((h, w, 3), 42, dtype=np.uint8)

    def isOpened(self):
        return self._opened and not self.released

    def get(self, prop):
        if prop == m.cv2.CAP_PROP_FRAME_WIDTH:
            return float(self.w)
        if prop == m.cv2.CAP_PROP_FRAME_HEIGHT:
            return float(self.h)
        return 25.0

    def _next_ok(self):
        if not self.isOpened():
            return False
        i = min(self.idx, len(self.script) - 1)
        self.idx += 1
        return bool(self.script[i])

    def grab(self):
        time.sleep(0.005)
        return self._next_ok()

    def retrieve(self):
        return True, self._frame.copy()

    def read(self):
        ok = self._next_ok()
        return (True, self._frame.copy()) if ok else (False, None)

    def release(self):
        self.released = True
        self._opened = False


def test_transient_single_frame_drop_does_not_deadlock_camera(monkeypatch):
    """Regression test for the 7-hour '间隔 5s' self-deadlock bug:
    dropping a couple of frames while _reader is alive must NOT enter down=True."""
    # Prime succeeds (1st), then 2 failed grabs, then healthy forever
    cap = FakeCap([True, False, False, True])
    monkeypatch.setattr(m, "open_camera", lambda **kw: cap)

    cam = m.CameraStream(1, "cam6", 320, 240, 25, backend="auto")
    assert not cam.down
    # Backend must NOT be forced to dshow on reconnect
    assert cam._retry_kwargs["backend"] == cam._open_kwargs["backend"]

    cam.start_reader()
    try:
        # Poll rapidly 10 times across transient failure window
        for i in range(10):
            frame, is_real = cam.read_resilient(1000.0 + i * 0.01)
            assert frame.shape == (240, 320, 3)
            time.sleep(0.01)
        assert not cam.down, "Transient 1-2 frame drop must not mark camera down!"
        frame, is_real = cam.read_resilient(1001.0)
        assert is_real
    finally:
        cam.stop_reader()
        cam.release()


def test_sustained_failure_exits_reader_and_background_reconnects(monkeypatch):
    """When grab() fails >= DOWN_AFTER_SEC, reader exits cleanly and background reconnect recovers."""
    first_cap = FakeCap([True, False])  # primes once, then fails forever
    second_cap = FakeCap([True])        # healthy replacement camera
    calls = []

    def fake_open(**kw):
        calls.append(kw)
        return first_cap if len(calls) == 1 else second_cap

    monkeypatch.setattr(m, "open_camera", fake_open)
    monkeypatch.setattr(m.CameraStream, "DOWN_AFTER_SEC", 0.15)
    monkeypatch.setattr(m.CameraStream, "RETRY_MIN_INTERVAL", 0.05)

    cam = m.CameraStream(2, "cam5", 320, 240, 25, backend="auto")
    cam.start_reader()
    try:
        deadline = time.time() + 1.0
        while time.time() < deadline and not cam._reader_dead.is_set():
            time.sleep(0.02)
        assert cam._reader_dead.is_set()
        assert first_cap.released

        t0 = time.time()
        # First call detects reader_dead -> enters down
        _, is_real = cam.read_resilient(t0)
        assert cam.down and not is_real

        # Wait past RETRY_MIN_INTERVAL and trigger non-blocking background reconnect
        reconnected = False
        for step in range(30):
            time.sleep(0.03)
            _, is_real = cam.read_resilient(t0 + 0.1 + step * 0.03)
            if not cam.down and is_real:
                reconnected = True
                break
        assert reconnected, "Camera failed to auto-reconnect in background!"
        assert len(calls) >= 2
        assert calls[-1]["backend"] == "auto"
    finally:
        cam.stop_reader()
        cam.release()


def test_hwid_dynamic_index_remap_and_missing_protection(monkeypatch):
    opened_indices = []

    def fake_open(**kw):
        opened_indices.append(kw["index"])
        return FakeCap([True])

    monkeypatch.setattr(m, "open_camera", fake_open)
    # Case 1: configured index=0, but WinRT finds hwid at index=1 -> opens 1
    monkeypatch.setattr(m, "_resolve_win_camera_index", lambda hw: (1, True))
    cam4 = m.CameraStream(0, "cam4", 320, 240, 25, hwid="7&18e21d43")
    assert not cam4.down
    assert cam4.index == 1 and opened_indices == [1]
    cam4.release()

    # Case 2: hwid missing from system -> does NOT open wrong index!
    opened_indices.clear()
    monkeypatch.setattr(m, "_resolve_win_camera_index", lambda hw: (None, True))
    cam6 = m.CameraStream(1, "cam6", 320, 240, 25, hwid="8&a76c342")
    assert cam6.down
    assert opened_indices == [], "Must never open another cage's index when hwid is missing!"
    cam6.release()


def test_plan_win_camera_indices_hwid_first_with_port_swap_fallback():
    # Normal match: cam4->1, cam5->0, cam6->2
    specs = [("cam4", 0, "18e21d43"), ("cam5", 2, "33eaab46"), ("cam6", 1, "144a71ea")]
    links_normal = [
        r"\\?\usb#vid_2bdf&pid_0289&mi_00#7&33eaab46&0&0000#global",
        r"\\?\usb#vid_2bdf&pid_0289&mi_00#7&18e21d43&0&0000#global",
        r"\\?\usb#vid_2bdf&pid_0289&mi_00#8&144a71ea&0&0000#global",
    ]
    assert m._plan_win_camera_indices(specs, links_normal) == [
        (1, "hwid"), (0, "hwid"), (2, "hwid"),
    ]

    # Port swap: cam5 & cam6 got new USB IDs, cam4 still matches index 1
    links_swapped = [
        r"\\?\usb#vid_2bdf&pid_0289&mi_00#7&NEW_AAA&0&0000#global",
        r"\\?\usb#vid_2bdf&pid_0289&mi_00#7&18e21d43&0&0000#global",
        r"\\?\usb#vid_2bdf&pid_0289&mi_00#8&NEW_BBB&0&0000#global",
    ]
    res = m._plan_win_camera_indices(specs, links_swapped)
    assert res[0] == (1, "hwid")
    assert res[1] == (2, "reassigned")
    assert res[2] == (0, "reassigned")
    assert len({idx for idx, _ in res}) == 3

    # Genuinely unplugged: only 2 cameras exist, cam6 stays None (must NOT steal cam4 or cam5!)
    links_missing = [
        r"\\?\usb#vid_2bdf&pid_0289&mi_00#7&33eaab46&0&0000#global",
        r"\\?\usb#vid_2bdf&pid_0289&mi_00#7&18e21d43&0&0000#global",
    ]
    res2 = m._plan_win_camera_indices(specs, links_missing)
    assert res2 == [(1, "hwid"), (0, "hwid"), (None, "missing")]
