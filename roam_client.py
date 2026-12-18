"""多机蓝牙智能漫游 & 心跳上报客户端（仅用 Python 标准库，零第三方依赖）。

工作方式：
- 每 3 秒向 HUB_URL（默认 http://192.168.2.140:8283）发送一次本机在线心跳与各 IMU 状态
  （连接状态 / 实时 Hz / 扫描 RSSI / 静止秒数）；
- 接收调度中心下发的 allow_imus / release_imus；
- 断网兜底：若超过 15 秒连不上服务器（如 VPN 断开），自动放行全部项圈、不触发断开，
  无缝退回本地独立运行模式，绝不影响正常采集。

环境变量：
- HUB_URL            默认 http://192.168.2.140:8283（设为 off / 0 可完全关闭）
- ROAM_COLLECTOR_ID  采集机标识（record_multicam.sh 自动填入 SITE_ALIAS / SITE）
- ROAM_ROLE          indoor / outdoor（留空由服务端按 collector_id 自动识别）
- ROAM_MODE          1=启用智能漫游切管（默认）；0=仅上报心跳监控、不干预连接
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import socket
import time
import urllib.request


class RoamController:
    def __init__(self, devices: list, scanner=None, cameras=None):
        raw_url = os.environ.get("HUB_URL", "http://192.168.2.140:8283").strip()
        self.enabled = raw_url.lower() not in ("", "0", "off", "false", "none")
        self.hub_url = raw_url.rstrip("/")
        self.roam_mode = os.environ.get("ROAM_MODE", "1").strip().lower() not in ("0", "off", "false")
        self.collector_id = (
            os.environ.get("ROAM_COLLECTOR_ID")
            or os.environ.get("SITE_ALIAS")
            or os.environ.get("SITE")
            or socket.gethostname()
        ).strip()
        self.site = (os.environ.get("SITE") or self.collector_id).strip()
        self.role = os.environ.get("ROAM_ROLE", "").strip() or None
        self.hostname = socket.gethostname()
        self.devices = devices or []
        self.scanner = scanner
        self.cameras = cameras or []

        self._release: set[str] = set()
        self._owners: dict[str, dict] = {}
        self._server_roam_enabled = True
        self._last_ok = 0.0
        self._last_err_log = 0.0
        self._last_snap_ts = 0.0
        self._prev_acc: dict[str, tuple[float, float, float]] = {}
        self._still_since: dict[str, float] = {}

    def _is_hub_fresh(self) -> bool:
        return self.enabled and self.roam_mode and self._server_roam_enabled and (time.monotonic() - self._last_ok) < 15.0

    def should_connect(self, label: str) -> bool:
        if not self._is_hub_fresh():
            return True
        return label.lower() not in self._release

    def should_release(self, label: str) -> bool:
        if not self._is_hub_fresh():
            return False
        return label.lower() in self._release

    def owner_of(self, label: str) -> str:
        ov = self._owners.get(label.lower()) or {}
        return str(ov.get("owner") or "")

    def _update_still_sec(self, d, now: float) -> float:
        lbl = d.label.lower()
        if not getattr(d, "connected", False):
            self._still_since.pop(lbl, None)
            self._prev_acc.pop(lbl, None)
            return 0.0
        latest = None
        try:
            if hasattr(d, "latest_row"):
                latest = d.latest_row()
            elif hasattr(d, "buf") and d.buf:
                latest = d.buf[-1]
        except Exception:
            latest = None
        if not isinstance(latest, dict):
            return 0.0
        ax = float(latest.get("acc_x", 0.0))
        ay = float(latest.get("acc_y", 0.0))
        az = float(latest.get("acc_z", 0.0))
        prev = self._prev_acc.get(lbl)
        self._prev_acc[lbl] = (ax, ay, az)
        if prev is None:
            self._still_since[lbl] = now
            return 0.0
        delta = math.sqrt((ax - prev[0]) ** 2 + (ay - prev[1]) ** 2 + (az - prev[2]) ** 2)
        if delta < 0.04:
            self._still_since.setdefault(lbl, now)
            return round(max(0.0, now - self._still_since[lbl]), 1)
        self._still_since[lbl] = now
        return 0.0

    def _send_once(self) -> dict | None:
        now = time.monotonic()
        imus_payload = []
        for d in self.devices:
            raw_mac = str(getattr(d, "mac", None) or "").strip()
            ident = str(getattr(d, "ident", None) or "").strip()
            mac = raw_mac if (raw_mac and raw_mac.lower() != "unknown") else ""
            if not mac and self.scanner is not None and hasattr(self.scanner, "resolve_mac"):
                try:
                    mac = self.scanner.resolve_mac(ident) or ""
                except Exception:
                    mac = ""
            rssi = None
            if self.scanner is not None and hasattr(self.scanner, "get_rssi"):
                try:
                    if mac:
                        rssi = self.scanner.get_rssi(mac)
                    if rssi is None and ident:
                        rssi = self.scanner.get_rssi(ident)
                except Exception:
                    rssi = None
            hz = 0.0
            try:
                hz = round(float(d.current_hz()), 1)
            except Exception:
                hz = 0.0
            imus_payload.append({
                "imu": d.label,
                "mac": mac or raw_mac or ident,
                "dog_name": str(getattr(d, "dog_name", "") or ""),
                "connected": bool(getattr(d, "connected", False)),
                "hz": hz,
                "rssi": rssi,
                "still_sec": self._update_still_sec(d, now),
                "battery_pct": getattr(d, "battery_pct", None),
                "battery_volts": getattr(d, "battery_volts", None),
                "battery_charging": bool(getattr(d, "battery_charging", False)),
            })

        cams_payload = []
        now_wall = time.time()
        for c in self.cameras:
            is_down = bool(getattr(c, "down", False))
            down_s = 0.0
            if is_down and hasattr(c, "down_seconds"):
                try:
                    down_s = round(float(c.down_seconds(now_wall)), 1)
                except Exception:
                    down_s = 0.0
            fps = 0.0
            if not is_down:
                try:
                    fps = float(len(getattr(c, "ts_window", ()) or ()))
                except Exception:
                    fps = 0.0
            cams_payload.append({
                "label": str(getattr(c, "label", "")),
                "connected": not is_down,
                "fps": round(fps, 1),
                "down_sec": down_s,
            })

        body = {
            "collector_id": self.collector_id,
            "hostname": self.hostname,
            "site": self.site,
            "role": self.role,
            "cameras": cams_payload,
            "imus": imus_payload,
        }
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.hub_url}/api/v1/collector/heartbeat",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        return raw.get("data", raw) if isinstance(raw, dict) else None

    def _upload_snapshots_once(self) -> None:
        if not self.cameras:
            return
        try:
            import cv2
        except Exception:
            return
        import urllib.parse
        cid_q = urllib.parse.quote(self.collector_id, safe="")
        for c in self.cameras:
            if getattr(c, "down", False):
                continue
            frame = getattr(c, "last_frame", None)
            if frame is None:
                try:
                    lk = getattr(c, "_latest_lock", None)
                    if lk is not None:
                        with lk:
                            lat = getattr(c, "_latest", None)
                            if lat and lat[0] and lat[1] is not None:
                                frame = lat[1]
                except Exception:
                    frame = None
            if frame is None:
                continue
            try:
                h, w = frame.shape[:2]
                if w > 480:
                    nh = max(1, int(round(h * 480.0 / w)))
                    small = cv2.resize(frame, (480, nh))
                else:
                    small = frame
                ok_enc, buf = cv2.imencode(".jpg", small, [int(cv2.IMWRITE_JPEG_QUALITY), 68])
                if not ok_enc:
                    continue
                cam_q = urllib.parse.quote(str(getattr(c, "label", "cam")), safe="")
                req = urllib.request.Request(
                    f"{self.hub_url}/api/v1/collector/snapshot/{cid_q}/{cam_q}",
                    data=buf.tobytes(),
                    headers={"Content-Type": "image/jpeg"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3.0) as _r:
                    _r.read()
            except Exception:
                pass

    async def run(self, stop_event) -> None:
        if not self.enabled:
            return
        print(f"[漫游调度] 已开启心跳上报 → {self.hub_url} (collector={self.collector_id}, roam={'ON' if self.roam_mode else 'OFF'}, cams={len(self.cameras)})")
        while not stop_event.is_set():
            try:
                res = await asyncio.to_thread(self._send_once)
                if isinstance(res, dict):
                    self._last_ok = time.monotonic()
                    self._server_roam_enabled = bool(res.get("roam_enabled", True))
                    self._release = {str(x).lower() for x in (res.get("release_imus") or [])}
                    self._owners = res.get("owners") or {}
                if self.cameras and (time.monotonic() - self._last_snap_ts) >= 12.0:
                    self._last_snap_ts = time.monotonic()
                    await asyncio.to_thread(self._upload_snapshots_once)
            except Exception as e:
                now = time.monotonic()
                if now - self._last_err_log > 60.0:
                    self._last_err_log = now
                    print(f"[漫游调度] 暂无法连接调度中心 ({e})，自动保持本地独立采集模式")
            await asyncio.sleep(3.0)
