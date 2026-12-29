#!/usr/bin/env python3
"""Host-side daemon for daily cache detection, cleanup, and verified NAS copy.

- Polls /home/toky/ai_data/.collector_hub/sync_req/*.json every 1.5s
- Periodically scans the latest 14 day directories on pc1, pc2, pc3, yingpeng
  against /home/toky/ai_data/data_raw/<day_dir> (exact byte-size verification)
- Writes scan snapshot to /home/toky/ai_data/.collector_hub/sync_status.json
- Writes live job progress to /home/toky/ai_data/.collector_hub/sync_jobs.json
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date as _date
import json
from datetime import datetime, timedelta
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time

HUB_DIR = Path("/home/toky/ai_data/.collector_hub")
NAS_RAW_DIR = Path("/home/toky/ai_data/data_raw")
REQ_DIR = HUB_DIR / "sync_req"
DIAG_REQ_DIR = HUB_DIR / "diag_req"
DIAG_RES_DIR = HUB_DIR / "diag_res"
STATUS_FILE = HUB_DIR / "sync_status.json"
JOBS_FILE = HUB_DIR / "sync_jobs.json"
_CANCEL_LOCK = threading.Lock()
_CANCEL_KEYS: set[tuple[str, str]] = set()

HUB_DIR.mkdir(parents=True, exist_ok=True)
REQ_DIR.mkdir(parents=True, exist_ok=True)

MAX_DAYS = 14
AUTO_SCAN_INTERVAL_S = 300.0

COLLECTORS: dict[str, dict[str, str]] = {
    "bolangwang1": {
        "ssh_host": "pc1",
        "workdir": r"D:\witmotion_imu",
        "posix_dir": "/d/witmotion_imu",
        "scp_dir": "D:/witmotion_imu",
        "cleanup_kind": "gouchang",
        "site_arg": "bolangwang1",
    },
    "bolangwang2": {
        "ssh_host": "pc2",
        "workdir": r"D:\witmotion_imu",
        "posix_dir": "/d/witmotion_imu",
        "scp_dir": "D:/witmotion_imu",
        "cleanup_kind": "gouchang",
        "site_arg": "bolangwang2",
    },
    "bolangwang3": {
        "ssh_host": "pc3",
        "workdir": r"D:\witmotion_imu",
        "posix_dir": "/d/witmotion_imu",
        "scp_dir": "D:/witmotion_imu",
        "cleanup_kind": "gouchang_noshared",
        "site_arg": "bolangwang3",
    },
    "yingpeng": {
        "ssh_host": "yingpeng",
        "workdir": r"C:\Users\user\Downloads\witmotion_imu",
        "posix_dir": "/c/Users/user/Downloads/witmotion_imu",
        "scp_dir": "C:/Users/user/Downloads/witmotion_imu",
        "cleanup_kind": "yingpeng",
        "site_arg": "yingpeng",
    },
}

# Exact KEEP_PAIRS from sites/影棚.env
_YP_KEEP_BOTH = {"cam1_imu1", "cam2_imu2", "cam3_imu3"}
_YP_KEEP_CSV = {"cam1_imu4", "cam1_imu5", "cam1_imu6", "cam1_imu7", "cam1_imu8"}

_RE_DAY = re.compile(r"^(\d{4})_(\d{1,2})_(\d{1,2})(?:_([A-Za-z0-9_-]+))?$")
_RE_GC_ROOT_CSV = re.compile(r"^multicam_\d+_\d+\.csv$", re.IGNORECASE)
_RE_GC_META = re.compile(r"_meta\.csv$", re.IGNORECASE)
_RE_GC_IMU_RAW = re.compile(r"^multicam_\d+_\d+_imu\d+_raw\.csv$", re.IGNORECASE)
_RE_GC_CAM_RAW = re.compile(r"^multicam_\d+_\d+_cam(\d+)_raw\.mp4$", re.IGNORECASE)
_RE_GC_CAM7_PAIR = re.compile(r"^multicam_\d+_\d+_cam7_imu\d+_raw\.(mp4|csv)$", re.IGNORECASE)
_RE_PAIR_FILE = re.compile(r"_((cam\d+)_(imu\d+))_(?:raw|resampled\d+hz)\.(mp4|csv)$", re.IGNORECASE)

_state_lock = threading.RLock()
_pc_locks: dict[str, threading.Lock] = {k: threading.Lock() for k in COLLECTORS}
_cached_rows: dict[str, list[dict]] = {}
_pc_disks: dict[str, list[dict]] = {}
_pc_errors: dict[str, str] = {}
_pc_hourly_health: dict[str, dict] = {}
_last_hourly_check_key: tuple[int, int, int, int] | None = None
_jobs: dict[str, dict] = {}
_last_scan_ts: float = 0.0


def _write_json(path: Path, data: dict) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    tmp = path.with_name(f".{path.name}.{threading.get_ident()}.tmp")
    last_exc: Exception | None = None
    for attempt in range(4):
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
            return
        except OSError as exc:
            last_exc = exc
            time.sleep(0.15 * (attempt + 1))
    # Fallback direct write if CIFS/SMB blocks atomic rename
    try:
        path.write_text(payload, encoding="utf-8")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    except OSError as exc:
        print(f"[host_sync_watcher] _write_json failed ({path}): {last_exc} / {exc}", flush=True)


def _save_jobs() -> None:
    with _state_lock:
        now = time.time()
        # Keep running jobs + finished jobs from last 30 min
        pruned = {
            k: v
            for k, v in _jobs.items()
            if v.get("status") in ("pending", "running")
            or (now - float(v.get("finished_at") or v.get("updated_at") or 0.0) < 1800.0)
        }
        _jobs.clear()
        _jobs.update(pruned)
        _write_json(JOBS_FILE, {"updated_at": round(now, 1), "jobs": list(_jobs.values())})


def _save_status() -> None:
    with _state_lock:
        rows: list[dict] = []
        for cid in ("bolangwang1", "bolangwang2", "bolangwang3", "yingpeng"):
            rows.extend(_cached_rows.get(cid, []))
        rows.sort(key=lambda r: (r.get("day_sort", ""), r.get("collector_id", "")), reverse=True)
        prev_dt = datetime.now() - timedelta(hours=1)
        payload = {
            "scanned_at": round(time.time(), 1),
            "errors": dict(_pc_errors),
            "disks": dict(_pc_disks),
            "hourly_health": {
                "checked_at": round(time.time(), 1),
                "target_hour": prev_dt.strftime("%Y-%m-%d %H:00"),
                "pcs": dict(_pc_hourly_health),
            },
            "rows": rows,
        }
        _write_json(STATUS_FILE, payload)


def _day_sort_key(day_dir: str) -> tuple[str, bool]:
    m = _RE_DAY.match(day_dir)
    if not m:
        return ("", False)
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    today = _date.today()
    is_today = (y == today.year and mo == today.month and d == today.day)
    return (f"{y:04d}-{mo:02d}-{d:02d}", is_today)


def _is_cache_file(fname: str, cleanup_kind: str) -> bool:
    if cleanup_kind in ("gouchang", "gouchang_shared7"):
        if _RE_GC_META.search(fname):
            return True
        if _RE_GC_ROOT_CSV.match(fname):
            return True
        if _RE_GC_IMU_RAW.match(fname):
            return True
        if _RE_GC_CAM7_PAIR.match(fname):
            return True
        m_cam = _RE_GC_CAM_RAW.match(fname)
        if m_cam:
            cam_num = m_cam.group(1)
            # On bolangwang3 (outdoor shared cam7), cam7_raw.mp4 is kept
            if cleanup_kind == "gouchang_shared7" and cam_num == "7":
                return False
            return True
        return False

    if cleanup_kind == "yingpeng":
        m = _RE_PAIR_FILE.search(fname)
        if m:
            pair = m.group(1).lower()
            ext = m.group(4).lower()
            if pair in _YP_KEEP_BOTH:
                return False
            if pair in _YP_KEEP_CSV and ext == "csv":
                return False
            return True
        return False

    return False


def _classify_day_files(files: list[tuple[str, int]], cleanup_kind: str) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """Split a day directory's files into (cache_list, keep_list), matching cleanup scripts exactly."""
    if cleanup_kind != "yingpeng":
        # cleanup_gouchang.sh 规则：
        # - _meta.csv / 合并总 csv / 未裁剪 imuN_raw.csv → 删
        # - 公用 cam7 的 cam7_imuN 配对（仅 SHARED_CAM=7 的狗场）→ 删
        # - camN_raw.mp4 只有在同一段里存在 camN_imuM_raw.mp4 配对（硬链接同一份数据）时才删，
        #   否则（这一段没有项圈连上）保留，绝不盲删
        pair_cams_by_seg: dict[str, set[str]] = {}
        for fname, _sz in files:
            m = _RE_PAIR_FILE.search(fname)
            if m and fname.lower().endswith(".mp4"):
                seg = fname[: m.start()]
                pair_cams_by_seg.setdefault(seg, set()).add(m.group(2).lower())

        cache_list: list[tuple[str, int]] = []
        keep_list: list[tuple[str, int]] = []
        # 统计每个时段是否有非空原始 imu_raw.csv（>4KB）但未生成任何配对文件 -> 保护整段原始材料
        unpaired_raw_segs: set[str] = set()
        for fname, sz in files:
            if _RE_GC_IMU_RAW.match(fname) and sz > 4096:
                seg = fname[: fname.lower().rfind("_imu")]
                if not pair_cams_by_seg.get(seg):
                    unpaired_raw_segs.add(seg)

        for fname, sz in files:
            is_cache = False
            if _RE_GC_META.search(fname):
                seg = fname[: fname.lower().rfind("_meta.csv")]
                if seg not in unpaired_raw_segs:
                    is_cache = True
            elif _RE_GC_ROOT_CSV.match(fname):
                seg = fname[:-4]
                if seg not in unpaired_raw_segs:
                    is_cache = True
            elif _RE_GC_IMU_RAW.match(fname):
                seg = fname[: fname.lower().rfind("_imu")]
                if pair_cams_by_seg.get(seg) or sz <= 4096:
                    is_cache = True
            elif cleanup_kind == "gouchang" and _RE_GC_CAM7_PAIR.match(fname):
                is_cache = True
            else:
                m_cam = _RE_GC_CAM_RAW.match(fname)
                if m_cam:
                    seg = fname[: fname.lower().rfind(f"_cam{m_cam.group(1)}_raw.mp4")]
                    if f"cam{m_cam.group(1)}" in pair_cams_by_seg.get(seg, set()):
                        is_cache = True
            (cache_list if is_cache else keep_list).append((fname, sz))
        return cache_list, keep_list

    # For yingpeng, mirror cleanup_resampled_pairs.sh's per-segment fallback protection:
    # if a camera or IMU has no preferred KEEP_PAIRS file in a segment, its fallback pair is kept (NOT cache).
    by_seg: dict[str, list[tuple[str, int]]] = {}
    non_pair: list[tuple[str, int]] = []
    for fname, sz in files:
        m = _RE_PAIR_FILE.search(fname)
        if not m:
            non_pair.append((fname, sz))
        else:
            seg = fname[: m.start()]
            by_seg.setdefault(seg, []).append((fname, sz))

    cache_list = []
    keep_list = list(non_pair)
    for _seg, seg_files in by_seg.items():
        seg_files_sorted = sorted(seg_files, key=lambda x: x[0])
        kept_names: set[str] = set()
        kept_cams_mp4: set[str] = set()
        kept_imus_csv: set[str] = set()

        # Pass 1: standard KEEP_PAIRS
        for fname, _sz in seg_files_sorted:
            m = _RE_PAIR_FILE.search(fname)
            if not m:
                continue
            pair = m.group(1).lower()
            cam = m.group(2).lower()
            imu = m.group(3).lower()
            ext = m.group(4).lower()
            if pair in _YP_KEEP_BOTH or (pair in _YP_KEEP_CSV and ext == "csv"):
                kept_names.add(fname)
                if ext == "mp4":
                    kept_cams_mp4.add(cam)
                elif ext == "csv":
                    kept_imus_csv.add(imu)

        # Pass 2: camera fallback (if a camera has mp4s in this segment but none kept yet, keep its first mp4+csv pair)
        all_cams = sorted({
            _RE_PAIR_FILE.search(fn).group(2).lower()
            for fn, _ in seg_files_sorted
            if _RE_PAIR_FILE.search(fn) and fn.lower().endswith(".mp4")
        })
        for cam in all_cams:
            if cam in kept_cams_mp4:
                continue
            for fname, _sz in seg_files_sorted:
                m = _RE_PAIR_FILE.search(fname)
                if m and m.group(2).lower() == cam and m.group(4).lower() == "mp4":
                    kept_names.add(fname)
                    kept_cams_mp4.add(cam)
                    csv_peer = fname[:-4] + ".csv"
                    if any(f == csv_peer for f, _ in seg_files_sorted):
                        kept_names.add(csv_peer)
                        kept_imus_csv.add(m.group(3).lower())
                    break

        # Pass 3: IMU fallback (if an IMU has csvs in this segment but none kept yet, keep its first csv)
        all_imus = sorted({
            _RE_PAIR_FILE.search(fn).group(3).lower()
            for fn, _ in seg_files_sorted
            if _RE_PAIR_FILE.search(fn) and fn.lower().endswith(".csv")
        })
        for imu in all_imus:
            if imu in kept_imus_csv:
                continue
            for fname, _sz in seg_files_sorted:
                m = _RE_PAIR_FILE.search(fname)
                if m and m.group(3).lower() == imu and m.group(4).lower() == "csv":
                    kept_names.add(fname)
                    kept_imus_csv.add(imu)
                    break

        for fname, sz in seg_files_sorted:
            if fname in kept_names:
                keep_list.append((fname, sz))
            else:
                cache_list.append((fname, sz))

    return cache_list, keep_list


def _ssh(host: str, remote_cmd: str, timeout: int = 40) -> tuple[int, str]:
    proc = subprocess.run(
        [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            host,
            remote_cmd,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    return proc.returncode, out.strip()


def _eval_hour_files(cid: str, files: list[tuple[str, int]], ymd: str, hh: str) -> dict:
    prefix = f"_{ymd}_{hh}"
    seg_files = [(f, sz) for f, sz in files if prefix in f]
    raw_cam = 0
    raw_imu = 0
    paired_csv = 0
    paired_mp4 = 0
    for f, sz in seg_files:
        fl = f.lower()
        m = _RE_PAIR_FILE.search(f)
        if m:
            if fl.endswith(".csv") and sz > 4096:
                paired_csv += 1
            elif fl.endswith(".mp4") and sz > 100_000:
                paired_mp4 += 1
        elif _RE_GC_CAM_RAW.match(f) and sz > 100_000:
            raw_cam += 1
        elif _RE_GC_IMU_RAW.match(f) and sz > 4096:
            raw_imu += 1

    is_outdoor = (cid == "bolangwang3")
    if is_outdoor:
        cam_mp4_sizes = [
            sz for f, sz in seg_files
            if f.lower().endswith(".mp4") and (_RE_GC_CAM_RAW.match(f) or _RE_PAIR_FILE.search(f))
        ]
        max_cam_sz = max(cam_mp4_sizes) if cam_mp4_sizes else 0
        # 正常 720p25 户外实拍每小时约 150~350MB；若相机断联仅写入黑屏 DISCONNECTED 占位帧，每小时仅 ~4.8MB
        if max_cam_sz >= 12_000_000:
            ok = True
            msg = f"{hh}:00 户外 cam7 落盘正常（{max_cam_sz / 1_048_576:.0f}MB）"
        elif max_cam_sz > 100_000:
            ok = False
            msg = f"{hh}:00 户外 cam7 画面断联（仅黑屏占位 {max_cam_sz / 1_048_576:.1f}MB）"
        else:
            ok = False
            msg = f"{hh}:00 户外 cam7 未生成视频！"
    else:
        if paired_csv > 0 and paired_mp4 > 0:
            ok = True
            msg = f"{hh}:00 落盘正常（配对 {paired_csv} 组）"
        elif raw_imu > 0 or raw_cam > 0:
            ok = False
            msg = f"{hh}:00 收尾配对失败（配对 0 组，原始视频 {raw_cam} / 原始 IMU {raw_imu}）"
        else:
            ok = False
            msg = f"{hh}:00 无任何录制文件（疑似停录或断联）"
    return {
        "ok": ok,
        "hour": f"{hh}:00",
        "paired_csv": paired_csv,
        "paired_mp4": paired_mp4,
        "raw_cam": raw_cam,
        "raw_imu": raw_imu,
        "message": msg,
    }


def _compute_hourly_health(cid: str, by_day: dict[str, list[tuple[str, int]]]) -> dict:
    now = datetime.now()
    prev = now - timedelta(hours=1)
    suffix = "yingpeng" if cid == "yingpeng" else "bolangwang"
    prev_day_dir = f"{prev.year}_{prev.month}_{prev.day}_{suffix}"
    prev_res = _eval_hour_files(cid, by_day.get(prev_day_dir, []), prev.strftime("%Y%m%d"), prev.strftime("%H"))

    # 同时巡检今天所有已结束的整点小时，防止错过更早的异常时段
    today_dir = f"{now.year}_{now.month}_{now.day}_{suffix}"
    today_files = by_day.get(today_dir, [])
    today_ymd = now.strftime("%Y%m%d")
    failed_today: list[dict] = []
    for h in range(0, now.hour):
        hh = f"{h:02d}"
        hr = _eval_hour_files(cid, today_files, today_ymd, hh)
        if not hr["ok"]:
            failed_today.append({"hour": f"{hh}:00", "message": hr["message"]})

    prev_res["day_dir"] = prev_day_dir
    prev_res["failed_hours_today"] = failed_today
    prev_res["checked_at"] = round(time.time(), 1)
    return prev_res


def _scan_one_pc(cid: str) -> list[dict]:
    cfg = COLLECTORS[cid]
    data_root = cfg["workdir"] + r"\data\multicam_multiimu"
    # Single PowerShell call: query C/D disk usage + list recent day directories and all top-level files with exact byte sizes
    ps = (
        f'powershell -NoProfile -Command "'
        f'Get-PSDrive -PSProvider FileSystem | Where-Object {{ $_.Name -in @(\'C\',\'D\') }} | ForEach-Object {{ '
        f'  $u = [int64]$_.Used; $f = [int64]$_.Free; $t = $u + $f; '
        f'  Write-Output (\'__DISK__|\' + $_.Name + \'|\' + $t + \'|\' + $u + \'|\' + $f) '
        f'}}; '
        f'$root = \'{data_root}\'; '
        f'if (-not (Test-Path $root)) {{ exit 0 }}; '
        f'Get-ChildItem -LiteralPath $root -Directory | ForEach-Object {{ '
        f'  $d = $_.Name; '
        f'  if ($d -match \'^\\d{{4}}_\\d{{1,2}}_\\d{{1,2}}\') {{ '
        f'    $files = Get-ChildItem -LiteralPath $_.FullName -File -ErrorAction SilentlyContinue; '
        f'    if (-not $files) {{ Write-Output ($d + \'||\') }} '
        f'    else {{ foreach ($f in $files) {{ Write-Output ($d + \'|\' + $f.Name + \'|\' + $f.Length) }} }} '
        f'  }} '
        f'}}"'
    )
    rc, out = _ssh(cfg["ssh_host"], ps, timeout=35)
    if rc != 0:
        with _state_lock:
            _pc_errors[cid] = f"SSH 扫描失败 (rc={rc}): {out[-140:]}"
        return _cached_rows.get(cid, [])

    disks: list[dict] = []
    by_day: dict[str, list[tuple[str, int]]] = {}
    for line in out.splitlines():
        line = line.strip()
        if "|" not in line:
            continue
        if line.startswith("__DISK__|"):
            dp = line.split("|")
            if len(dp) == 5:
                try:
                    drv = dp[1].strip().upper()
                    tot = int(dp[2])
                    used = int(dp[3])
                    free = int(dp[4])
                    pct = round(100.0 * used / tot, 1) if tot > 0 else 0.0
                    disks.append({
                        "drive": drv,
                        "total_bytes": tot,
                        "used_bytes": used,
                        "free_bytes": free,
                        "used_pct": pct,
                    })
                except ValueError:
                    pass
            continue
        parts = line.split("|", 2)
        if len(parts) != 3:
            continue
        day_dir, fname, sz_str = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if not _RE_DAY.match(day_dir):
            continue
        by_day.setdefault(day_dir, [])
        if fname:
            try:
                by_day[day_dir].append((fname, int(sz_str)))
            except ValueError:
                pass

    # Sort by date descending, keep latest MAX_DAYS
    day_items = sorted(by_day.items(), key=lambda kv: _day_sort_key(kv[0])[0], reverse=True)[:MAX_DAYS]
    rows: list[dict] = []
    for day_dir, files in day_items:
        day_sort, is_today = _day_sort_key(day_dir)
        nas_dir = NAS_RAW_DIR / day_dir
        nas_sizes: dict[str, int] = {}
        if nas_dir.is_dir():
            try:
                for entry in os.scandir(nas_dir):
                    if entry.is_file() and not entry.name.endswith(".part"):
                        try:
                            nas_sizes[entry.name] = entry.stat().st_size
                        except OSError:
                            pass
            except OSError:
                pass

        total_files = len(files)
        total_bytes = sum(sz for _, sz in files)
        cache_list, keep_list = _classify_day_files(files, cfg["cleanup_kind"])
        cache_files = len(cache_list)
        cache_bytes = sum(sz for _, sz in cache_list)
        keep_files = len(keep_list)
        keep_bytes = sum(sz for _, sz in keep_list)
        synced_files = 0
        synced_bytes = 0
        missing_names: list[str] = []
        mismatch_names: list[str] = []

        for fname, sz in keep_list:
            nsz = nas_sizes.get(fname)
            bak_sz = nas_sizes.get(f"{fname}.corrupt_bak") if fname.lower().endswith(".mp4") else None
            if nsz is None:
                missing_names.append(fname)
            elif nsz != sz and not (bak_sz == sz and nsz >= sz):
                mismatch_names.append(fname)
            else:
                synced_files += 1
                synced_bytes += sz

        missing_cnt = len(missing_names)
        mismatch_cnt = len(mismatch_names)

        if is_today:
            nas_status = "recording"
        elif keep_files == 0:
            nas_status = "empty"
        elif missing_cnt == 0 and mismatch_cnt == 0:
            nas_status = "synced"
        elif mismatch_cnt > 0:
            nas_status = "mismatch"
        elif synced_files > 0:
            nas_status = "partial"
        else:
            nas_status = "unsynced"

        rows.append({
            "key": f"{cid}::{day_dir}",
            "collector_id": cid,
            "day_dir": day_dir,
            "day_sort": day_sort,
            "is_today": is_today,
            "total_files": total_files,
            "total_bytes": total_bytes,
            "cache_files": cache_files,
            "cache_bytes": cache_bytes,
            "cache_clean": cache_files == 0,
            "keep_files": keep_files,
            "keep_bytes": keep_bytes,
            "synced_files": synced_files,
            "synced_bytes": synced_bytes,
            "missing_files": missing_cnt,
            "mismatch_files": mismatch_cnt,
            "missing_sample": missing_names[:6],
            "mismatch_sample": mismatch_names[:6],
            "nas_status": nas_status,
        })

    health = _compute_hourly_health(cid, by_day)
    with _state_lock:
        _cached_rows[cid] = rows
        if disks:
            disks.sort(key=lambda x: x["drive"])
            _pc_disks[cid] = disks
        _pc_hourly_health[cid] = health
        _pc_errors.pop(cid, None)
    return rows


_scan_busy_lock = threading.Lock()


def scan_all_pcs() -> None:
    global _last_scan_ts
    with ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(_scan_one_pc, list(COLLECTORS.keys())))
    _last_scan_ts = time.time()
    _save_status()


def _run_cleanup(cid: str, day_dir: str, job: dict) -> bool:
    cfg = COLLECTORS[cid]
    job["step"] = "cleanup"
    job["percent"] = 25
    job["message"] = "正在远程执行清理脚本..."
    job["updated_at"] = round(time.time(), 1)
    _save_jobs()

    if cfg["cleanup_kind"] == "yingpeng":
        bash_cmd = f"cd {cfg['posix_dir']} && ./cleanup_resampled_pairs.sh -y data/multicam_multiimu/{day_dir}"
    else:
        bash_cmd = f"cd {cfg['posix_dir']} && SITE={cfg['site_arg']} ./cleanup_gouchang.sh -y data/multicam_multiimu/{day_dir}"

    remote_cmd = f'"C:\\Program Files\\Git\\bin\\bash.exe" -lc "{bash_cmd}"'
    rc, out = _ssh(cfg["ssh_host"], remote_cmd, timeout=180)
    if rc != 0:
        job["status"] = "error"
        job["finished_at"] = round(time.time(), 1)
        job["message"] = f"清缓存失败 (rc={rc}): {out[-180:]}"
        _save_jobs()
        return False

    # Extract summary line if present
    summary = ""
    for line in reversed(out.splitlines()):
        if "删除完成" in line or "没有需要删除" in line:
            summary = line.strip()
            break
    job["percent"] = 85
    job["message"] = (summary or "缓存清理完成") + "，正在刷新检测..."
    job["updated_at"] = round(time.time(), 1)
    _save_jobs()
    _scan_one_pc(cid)
    _save_status()
    job["percent"] = 100
    job["message"] = summary or "缓存清理完成"
    job["updated_at"] = round(time.time(), 1)
    _save_jobs()
    return True


def _run_delete_synced(cid: str, day_dir: str, job: dict) -> bool:
    """严格二次逐文件校验（文件名 + 精确字节大小）全部与 NAS 一致后，安全删除本地目录释放磁盘。"""
    cfg = COLLECTORS[cid]
    _day_sort, is_today = _day_sort_key(day_dir)
    if is_today:
        job["status"] = "error"
        job["finished_at"] = round(time.time(), 1)
        job["message"] = "安全拦截：今天正在录制，禁止删除本地目录"
        _save_jobs()
        return False

    job["step"] = "delete_synced"
    job["percent"] = 15
    job["message"] = "删除前逐文件核对文件名与字节大小..."
    job["updated_at"] = round(time.time(), 1)
    _save_jobs()

    src_dir_win = f"{cfg['workdir']}\\data\\multicam_multiimu\\{day_dir}"
    ps_list = (
        f'powershell -NoProfile -Command "'
        f'if (-not (Test-Path -LiteralPath \'{src_dir_win}\')) {{ Write-Output \'__MISSING_DIR__\'; exit 0 }}; '
        f'Get-ChildItem -LiteralPath \'{src_dir_win}\' -File -ErrorAction SilentlyContinue '
        f'| ForEach-Object {{ Write-Output ($_.Name + \'|\' + $_.Length) }}"'
    )
    rc, out = _ssh(cfg["ssh_host"], ps_list, timeout=30)
    if rc != 0:
        job["status"] = "error"
        job["finished_at"] = round(time.time(), 1)
        job["message"] = f"删除前核对失败，无法读取远程目录 (rc={rc})"
        _save_jobs()
        return False

    if "__MISSING_DIR__" in out:
        _scan_one_pc(cid)
        _save_status()
        job["percent"] = 100
        job["message"] = "本地目录已不存在，无需删除"
        job["updated_at"] = round(time.time(), 1)
        _save_jobs()
        return True

    raw_files: list[tuple[str, int]] = []
    for line in out.splitlines():
        if "|" not in line:
            continue
        fname, sz_str = line.strip().split("|", 1)
        fname = fname.strip()
        if not fname:
            continue
        try:
            raw_files.append((fname, int(sz_str.strip())))
        except ValueError:
            continue

    _cache_list, keep_list = _classify_day_files(raw_files, cfg["cleanup_kind"])
    total_local_bytes = sum(sz for _, sz in raw_files)
    nas_dir = NAS_RAW_DIR / day_dir

    missing: list[str] = []
    mismatch: list[str] = []
    for fname, sz in keep_list:
        dst = nas_dir / fname
        if not dst.is_file():
            missing.append(fname)
            continue
        try:
            nsz = dst.stat().st_size
        except OSError:
            missing.append(fname)
            continue
        bak = nas_dir / f"{fname}.corrupt_bak"
        repaired_ok = (
            fname.lower().endswith(".mp4")
            and bak.is_file()
            and nsz >= sz
            and bak.stat().st_size == sz
        )
        if nsz != sz and not repaired_ok:
            mismatch.append(f"{fname}(本地{sz}B vs NAS{nsz}B)")

    if missing or mismatch:
        parts = []
        if missing:
            parts.append(f"NAS 缺失 {len(missing)} 个（如 {missing[0]}）")
        if mismatch:
            parts.append(f"字节大小不符/疑似损坏 {len(mismatch)} 个（如 {mismatch[0]}）")
        job["status"] = "error"
        job["finished_at"] = round(time.time(), 1)
        job["message"] = "安全拦截，拒绝删除：" + "；".join(parts) + "。请先补传校验通过后再删。"
        _save_jobs()
        return False

    job["percent"] = 55
    job["message"] = f"校验通过（{len(keep_list)} 个文件与 NAS 字节 100% 一致），正在删除本地目录..."
    job["updated_at"] = round(time.time(), 1)
    _save_jobs()

    ps_del = (
        f'powershell -NoProfile -Command "'
        f'Remove-Item -LiteralPath \'{src_dir_win}\' -Recurse -Force -ErrorAction Stop"'
    )
    rc2, out2 = _ssh(cfg["ssh_host"], ps_del, timeout=180)
    if rc2 != 0:
        job["status"] = "error"
        job["finished_at"] = round(time.time(), 1)
        job["message"] = f"删除本地目录失败 (rc={rc2}): {out2[-160:]}"
        _save_jobs()
        return False

    job["percent"] = 90
    job["message"] = "删除完成，正在刷新磁盘容量与目录状态..."
    job["updated_at"] = round(time.time(), 1)
    _save_jobs()
    _scan_one_pc(cid)
    _save_status()
    freed_gb = total_local_bytes / (1024 ** 3)
    job["percent"] = 100
    job["message"] = f"已核对 {len(keep_list)} 个文件与 NAS 字节完全一致，安全删除本地目录，释放 {freed_gb:.2f} GB"
    job["updated_at"] = round(time.time(), 1)
    _save_jobs()
    return True


_SITE_COPY_LOCKS: dict[str, threading.Lock] = {}
_SITE_COPY_LOCK_GUARD = threading.Lock()
SCP_BWLIMIT_KBIT = "48000"  # 48,000 Kbit/s (~6 MB/s) for built-in Intel AX203 (yingpeng)
SCP_BWLIMIT_KBIT_USB_WIFI = "20000"  # 20,000 Kbit/s (~2.4 MB/s) for AIC8800D80 USB WiFi+BT combo sticks (bolangwang1/2/3)


def _bwlimit_for(cid: str) -> str:
    return SCP_BWLIMIT_KBIT_USB_WIFI if cid.startswith("bolangwang") else SCP_BWLIMIT_KBIT


def _site_of(cid: str) -> str:
    if cid.startswith("bolangwang"):
        return "bolangwang"
    return cid


def _get_site_copy_lock(cid: str) -> threading.Lock:
    site = _site_of(cid)
    with _SITE_COPY_LOCK_GUARD:
        lk = _SITE_COPY_LOCKS.get(site)
        if lk is None:
            lk = threading.Lock()
            _SITE_COPY_LOCKS[site] = lk
        return lk


def _run_copy(cid: str, day_dir: str, job: dict) -> bool:
    site_lock = _get_site_copy_lock(cid)
    if not site_lock.acquire(blocking=False):
        job["step"] = "copy"
        job["message"] = f"排队等待同场地（{_site_of(cid)}）另一台采集机传完，避免挤爆网络..."
        job["updated_at"] = round(time.time(), 1)
        _save_jobs()
        site_lock.acquire()
    try:
        return _run_copy_locked(cid, day_dir, job)
    finally:
        site_lock.release()


def _run_copy_locked(cid: str, day_dir: str, job: dict) -> bool:
    cfg = COLLECTORS[cid]
    job["step"] = "copy"
    job["message"] = "正在核对本地与 NAS 文件差异..."
    job["updated_at"] = round(time.time(), 1)
    _save_jobs()

    # Get fresh file list for this day_dir
    src_dir_win = f"{cfg['workdir']}\\data\\multicam_multiimu\\{day_dir}"
    ps = (
        f'powershell -NoProfile -Command "'
        f'Get-ChildItem -LiteralPath \'{src_dir_win}\' -File -ErrorAction SilentlyContinue '
        f'| ForEach-Object {{ Write-Output ($_.Name + \'|\' + $_.Length) }}"'
    )
    rc, out = _ssh(cfg["ssh_host"], ps, timeout=30)
    if rc != 0:
        job["status"] = "error"
        job["finished_at"] = round(time.time(), 1)
        job["message"] = f"读取远程目录失败 (rc={rc})"
        _save_jobs()
        return False

    nas_dir = NAS_RAW_DIR / day_dir
    nas_dir.mkdir(parents=True, exist_ok=True)

    raw_files: list[tuple[str, int]] = []
    for line in out.splitlines():
        if "|" not in line:
            continue
        fname, sz_str = line.strip().split("|", 1)
        fname = fname.strip()
        if not fname:
            continue
        try:
            raw_files.append((fname, int(sz_str.strip())))
        except ValueError:
            continue

    _cache_list, keep_list = _classify_day_files(raw_files, cfg["cleanup_kind"])
    to_copy: list[tuple[str, int]] = []
    for fname, sz in keep_list:
        dst = nas_dir / fname
        if dst.is_file():
            try:
                nsz = dst.stat().st_size
                if nsz == sz:
                    continue
                bak = nas_dir / f"{fname}.corrupt_bak"
                if fname.lower().endswith(".mp4") and bak.is_file() and nsz >= sz and bak.stat().st_size == sz:
                    continue
            except OSError:
                pass
        to_copy.append((fname, sz))

    if not to_copy:
        job["percent"] = 100
        job["message"] = "所有文件已与 NAS 完整一致，无需重传"
        job["updated_at"] = round(time.time(), 1)
        _save_jobs()
        _scan_one_pc(cid)
        _save_status()
        return True

    total_need_files = len(to_copy)
    total_need_bytes = sum(sz for _, sz in to_copy)
    done_files = 0
    done_bytes = 0
    failed_files: list[str] = []
    job_t0 = time.time()
    # 滑动窗口测速：最近 ~8 秒内的 (时间, 累计字节) 采样
    speed_samples: list[tuple[float, int]] = [(job_t0, 0)]

    def _publish(idx: int, fname: str, cur_part_bytes: int) -> None:
        now_t = time.time()
        total_done = done_bytes + cur_part_bytes
        speed_samples.append((now_t, total_done))
        while len(speed_samples) > 2 and now_t - speed_samples[0][0] > 8.0:
            speed_samples.pop(0)
        t_a, b_a = speed_samples[0]
        win_speed = (total_done - b_a) / max(0.5, now_t - t_a)
        avg_speed = total_done / max(0.5, now_t - job_t0)
        speed = win_speed if win_speed > 0 else avg_speed
        remain = max(0, total_need_bytes - total_done)
        eta = int(remain / speed) if speed > 1024 else -1
        pct = int(round(100.0 * total_done / max(1, total_need_bytes)))
        job["percent"] = min(99, pct)
        job["copied_files"] = done_files
        job["need_files"] = total_need_files
        job["copied_bytes"] = total_done
        job["need_bytes"] = total_need_bytes
        job["speed_bps"] = round(speed, 1)
        job["avg_speed_bps"] = round(avg_speed, 1)
        job["eta_s"] = eta
        job["current_file"] = fname
        job["message"] = f"拷贝中 {idx}/{total_need_files}: {fname}"
        job["updated_at"] = round(now_t, 1)
        _save_jobs()

    cancelled = False
    consecutive_failures = 0
    circuit_tripped = False
    for idx, (fname, sz) in enumerate(to_copy, 1):
        with _CANCEL_LOCK:
            if (cid, day_dir) in _CANCEL_KEYS:
                cancelled = True
                break
        _publish(idx, fname, 0)

        remote_path = f"{cfg['ssh_host']}:{cfg['scp_dir']}/data/multicam_multiimu/{day_dir}/{fname}"
        dst = nas_dir / fname
        part = nas_dir / f".{fname}.part"

        ok_file = False
        for attempt in range(1, 4):
            try:
                if part.exists():
                    part.unlink()
                proc = subprocess.Popen(
                    [
                        "scp",
                        "-l", _bwlimit_for(cid),
                        "-o", "BatchMode=yes",
                        "-o", "ConnectTimeout=15",
                        "-o", "ServerAliveInterval=15",
                        "-o", "ServerAliveCountMax=4",
                        remote_path,
                        str(part),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                t_start = time.time()
                while proc.poll() is None:
                    with _CANCEL_LOCK:
                        if (cid, day_dir) in _CANCEL_KEYS:
                            cancelled = True
                            proc.terminate()
                            try:
                                proc.wait(timeout=3)
                            except Exception:
                                proc.kill()
                            break
                    if time.time() - t_start > 900:
                        proc.kill()
                        break
                    time.sleep(1.0)
                    try:
                        cur = part.stat().st_size if part.exists() else 0
                    except OSError:
                        cur = 0
                    _publish(idx, fname, min(cur, sz))
                if proc.returncode == 0 and part.is_file() and part.stat().st_size == sz:
                    os.replace(part, dst)
                    ok_file = True
                    break
            except Exception:
                pass
            if cancelled:
                break
            time.sleep(2.0 * attempt)

        if ok_file:
            done_files += 1
            done_bytes += sz
            consecutive_failures = 0
            # Give AIC8800D80 USB WiFi+BT combo stick a 2s thermal/RF cooldown breath after each large MP4
            if cid.startswith("bolangwang") and sz >= 10_000_000:
                time.sleep(2.0)
        else:
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass
            if cancelled:
                break
            failed_files.append(fname)
            consecutive_failures += 1
            if consecutive_failures >= 3:
                circuit_tripped = True
                break

    _scan_one_pc(cid)
    _save_status()

    elapsed = max(1.0, time.time() - job_t0)
    avg_mb = done_bytes / elapsed / (1024 * 1024)
    job["speed_bps"] = 0
    job["eta_s"] = -1

    with _CANCEL_LOCK:
        _CANCEL_KEYS.discard((cid, day_dir))
    if cancelled:
        job["status"] = "cancelled"
        job["finished_at"] = round(time.time(), 1)
        job["message"] = f"已手动停止（已完成 {done_files}/{total_need_files}，下次可继续补传）"
        _save_jobs()
        return False

    if failed_files:
        job["status"] = "error"
        job["finished_at"] = round(time.time(), 1)
        if circuit_tripped:
            job["message"] = (
                f"连续失败 {consecutive_failures} 个文件已自动熔断停止（请检查网络/VPN），"
                f"已拷 {done_files}/{total_need_files}，最近失败: {', '.join(failed_files[-3:])}"
            )
        else:
            job["message"] = f"已拷 {done_files}/{total_need_files}，失败 {len(failed_files)} 个（可重试）: {', '.join(failed_files[:3])}"
        _save_jobs()
        return False

    job["percent"] = 100
    job["copied_files"] = done_files
    job["need_files"] = total_need_files
    job["copied_bytes"] = done_bytes
    job["need_bytes"] = total_need_bytes
    job["message"] = (
        f"已完整同步 {done_files} 个文件到 NAS（字节校验全部通过），"
        f"用时 {int(elapsed // 60)}分{int(elapsed % 60)}秒，平均 {avg_mb:.1f} MB/s"
    )
    job["updated_at"] = round(time.time(), 1)
    _save_jobs()
    return True


def _execute_scan(req: dict) -> None:
    cid = str(req.get("collector_id") or "").strip()
    if cid in COLLECTORS:
        _scan_one_pc(cid)
        _save_status()
    else:
        scan_all_pcs()


# ── 排队规则 ─────────────────────────────────────────────────────────────
# 每台电脑有两条独立的队列（通道）：
#   cleanup 通道：一次只跑 1 个清缓存，其余同机清缓存按点击先后排队
#   copy    通道：一次只跑 1 个拷 NAS，其余同机拷贝按点击先后排队
# 同一台电脑的清缓存和拷贝可以同时进行；4 台电脑之间互不影响。
# 这样每台电脑同时最多只有 1 个删除 + 1 个传输，避免把 WiFi/蓝牙适配器压死。
LANES = ("cleanup", "copy")
_lane_queues: dict[tuple[str, str], "queue.Queue[dict]"] = {}
_lane_order: dict[tuple[str, str], list[str]] = {}
_lane_running: dict[tuple[str, str], str] = {}


def _refresh_positions(cid: str, lane: str) -> None:
    with _state_lock:
        running = 1 if _lane_running.get((cid, lane)) else 0
        for i, k in enumerate(_lane_order.get((cid, lane), [])):
            j = _jobs.get(k)
            if not j:
                continue
            ahead = i + running
            j["queue_pos"] = ahead
            j["message"] = f"排队中（前面还有 {ahead} 个）" if ahead > 0 else "排队中，马上开始"
            j["updated_at"] = round(time.time(), 1)
    _save_jobs()


def _enqueue(cid: str, day_dir: str, lane: str, then_copy: bool = False, action_name: str | None = None) -> None:
    key = f"{cid}::{day_dir}::{lane}"
    act = action_name or lane
    with _state_lock:
        ex = _jobs.get(key)
        if ex and ex.get("status") in ("pending", "running"):
            if then_copy:
                ex["then_copy"] = True
            return
        now = round(time.time(), 1)
        job = {
            "key": key,
            "row_key": f"{cid}::{day_dir}",
            "lane": lane,
            "collector_id": cid,
            "day_dir": day_dir,
            "action": act,
            "step": act,
            "then_copy": then_copy,
            "status": "pending",
            "percent": 0,
            "queue_pos": 0,
            "message": "排队中...",
            "queued_at": now,
            "started_at": now,
            "updated_at": now,
        }
        _jobs[key] = job
        _lane_order[(cid, lane)].append(key)
    _refresh_positions(cid, lane)
    _lane_queues[(cid, lane)].put(job)


def _lane_worker(cid: str, lane: str) -> None:
    q = _lane_queues[(cid, lane)]
    while True:
        job = q.get()
        key = job["key"]
        with _state_lock:
            order = _lane_order[(cid, lane)]
            if key in order:
                order.remove(key)
            _lane_running[(cid, lane)] = key
            job["status"] = "running"
            job["queue_pos"] = 0
            job["started_at"] = round(time.time(), 1)
            job["updated_at"] = job["started_at"]
        _refresh_positions(cid, lane)
        ok = False
        try:
            if job.get("action") == "delete_synced":
                ok = _run_delete_synced(cid, job["day_dir"], job)
            elif lane == "cleanup":
                ok = _run_cleanup(cid, job["day_dir"], job)
            else:
                ok = _run_copy(cid, job["day_dir"], job)
            if ok:
                job["status"] = "done"
                job["finished_at"] = round(time.time(), 1)
        except Exception as exc:
            job["status"] = "error"
            job["finished_at"] = round(time.time(), 1)
            job["message"] = f"执行异常: {exc}"
        finally:
            with _state_lock:
                _lane_running.pop((cid, lane), None)
            try:
                _save_jobs()
                _refresh_positions(cid, lane)
            except Exception as _fexc:
                print(f"[host_sync_watcher] lane {cid}/{lane} save error: {_fexc}", flush=True)
            q.task_done()
        if ok and lane == "cleanup" and job.get("then_copy"):
            _enqueue(cid, job["day_dir"], "copy")


def _handle_request(req_path: Path, req: dict) -> None:
    action = str(req.get("action") or "").strip().lower()
    cid = str(req.get("collector_id") or "").strip()
    day_dir = str(req.get("day_dir") or "").strip()
    try:
        req_path.unlink(missing_ok=True)
    except OSError:
        pass

    if action == "scan":
        threading.Thread(target=_execute_scan, args=(req,), daemon=True).start()
        return
    if cid not in COLLECTORS or not _RE_DAY.match(day_dir):
        return
    if action == "cleanup":
        _enqueue(cid, day_dir, "cleanup")
    elif action == "copy":
        with _CANCEL_LOCK:
            _CANCEL_KEYS.discard((cid, day_dir))
        _enqueue(cid, day_dir, "copy")
    elif action == "cleanup_and_copy":
        with _CANCEL_LOCK:
            _CANCEL_KEYS.discard((cid, day_dir))
        _enqueue(cid, day_dir, "cleanup", then_copy=True)
    elif action == "delete_synced":
        _enqueue(cid, day_dir, "cleanup", action_name="delete_synced")
    elif action == "stop_copy":
        with _CANCEL_LOCK:
            _CANCEL_KEYS.add((cid, day_dir))
        # Also mark any queued/running copy job as stopping
        with _state_lock:
            for jb in _jobs.values():
                if jb.get("collector_id") == cid and jb.get("day_dir") == day_dir and jb.get("action") == "copy" and jb.get("status") in ("pending", "queued", "running"):
                    jb["message"] = "正在停止传输..."
                    jb["updated_at"] = round(time.time(), 1)
        _save_jobs()



def _run_imu_diagnose(req_path: Path, req: dict) -> None:
    req_id = str(req.get("req_id") or req_path.stem)
    cid = str(req.get("collector_id") or "").strip()
    imu_label = str(req.get("imu_label") or "").strip().lower()
    res_path = DIAG_RES_DIR / f"{req_id}.json"
    DIAG_RES_DIR.mkdir(parents=True, exist_ok=True)
    try:
        req_path.unlink(missing_ok=True)
    except OSError:
        pass

    if cid not in COLLECTORS or not re.match(r"^imu\d+$", imu_label):
        _write_json(res_path, {"ok": False, "error": "参数无效"})
        return

    cfg = COLLECTORS[cid]
    wd = cfg["workdir"]
    known_mac = ""
    try:
        _st = json.loads((HUB_DIR / "state.json").read_text(encoding="utf-8"))
        for _c in (_st.get("collectors") or {}).values():
            for _im in (_c.get("imus") or []):
                if str(_im.get("imu") or "").strip().lower() == imu_label and _im.get("mac"):
                    known_mac = str(_im["mac"]).strip().upper()
                    break
            if known_mac:
                break
    except Exception:
        pass
    today_log = f"{wd}\\logs\\record_multicam_{datetime.now().strftime('%Y-%m-%d')}.log"
    py_exe = f"{wd}\\.tools\\miniconda3\\python.exe"

    # Remote python script run on the collector PC:
    # 1) Find MAC from running imu_camera_sync cmdline or log
    # 2) Read last 15 log lines mentioning imu_label
    # 3) Run 5s BleakScanner.discover(return_adv=True) to check if MAC is broadcasting + RSSI
    remote_py = f"""
import asyncio, json, re, subprocess
from pathlib import Path

imu_label = {imu_label!r}
log_path = Path({today_log!r})
mac = {known_mac!r}
log_lines = []

# 1) Get MAC from running python cmdline
try:
    ps = "Get-CimInstance Win32_Process | Where-Object {{ $_.Name -eq 'python.exe' -and $_.CommandLine -like '*imu_camera_sync*' }} | Select-Object -First 1 -ExpandProperty CommandLine"
    out = subprocess.check_output(["powershell", "-NoProfile", "-Command", ps], text=True, errors="replace", timeout=6)
    imus = re.findall(r"--imu\s+wit=([0-9A-Fa-f:]+)", out)
    labels = re.findall(r"--imu-label\s+(\S+)", out)
    for m, lb in zip(imus, labels):
        if lb.lower() == imu_label:
            mac = m.upper()
            break
except Exception:
    pass

# 2) Read today's log lines mentioning imu_label
if log_path.exists():
    raw = log_path.read_bytes()
    # Tail last 400KB for speed
    chunk = raw[-400000:] if len(raw) > 400000 else raw
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError:
        text = chunk.decode("gbk", errors="replace")
    pat = re.compile(r"\b" + re.escape(imu_label) + r"\b", re.IGNORECASE)
    matched = [ln.strip() for ln in text.splitlines() if pat.search(ln)]
    log_lines = matched[-15:]
    if not mac:
        for ln in reversed(matched):
            mm = re.search(r"([0-9A-Fa-f]{{2}}(?::[0-9A-Fa-f]{{2}}){{5}})", ln)
            if mm:
                mac = mm.group(1).upper()
                break

# 3) Live 5s BLE scan
ble_found = False
ble_rssi = None
ble_name = ""
ble_err = ""
try:
    from bleak import BleakScanner
    async def _scan():
        devs = await BleakScanner.discover(timeout=5.0, return_adv=True)
        for addr, (d, adv) in devs.items():
            if mac and addr.upper() == mac:
                return True, adv.rssi, (d.name or "")
        return False, None, ""
    ble_found, ble_rssi, ble_name = asyncio.run(_scan())
except Exception as e:
    ble_err = str(e)[:120]

print(json.dumps({{
    "mac": mac,
    "ble_found": ble_found,
    "ble_rssi": ble_rssi,
    "ble_name": ble_name,
    "ble_err": ble_err,
    "log_lines": log_lines,
}}, ensure_ascii=False))
"""
    import base64
    b64 = base64.b64encode(remote_py.encode("utf-8")).decode("ascii")
    ps_cmd = (
        'powershell -NoProfile -Command "'
        f"$code = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64}')); "
        "$env:PYTHONUTF8 = '1'; "
        f"$py = if (Test-Path '{py_exe}') {{ '{py_exe}' }} else {{ 'python' }}; "
        "$code | & $py -"
        '"'
    )
    rc, out = _ssh(cfg["ssh_host"], ps_cmd, timeout=22)
    if rc != 0:
        _write_json(res_path, {"ok": False, "error": f"远程诊断失败 (rc={rc}): {out[-180:]}"})
        return

    # Parse last JSON line
    parsed = None
    for ln in reversed(out.splitlines()):
        ln = ln.strip()
        if ln.startswith("{") and ln.endswith("}"):
            try:
                parsed = json.loads(ln)
                break
            except Exception:
                pass
    if not parsed:
        _write_json(res_path, {"ok": False, "error": f"诊断输出解析失败: {out[-180:]}"})
        return

    # Check live hub state for this IMU across all 4 PCs
    live_connected = False
    live_hz = 0.0
    other_pcs = []
    try:
        st = json.loads((HUB_DIR / "state.json").read_text(encoding="utf-8"))
        for c_id, c_obj in (st.get("collectors") or {}).items():
            for im in (c_obj.get("imus") or []):
                if str(im.get("imu") or "").strip().lower() == imu_label:
                    if c_id == cid:
                        live_connected = bool(im.get("connected"))
                        live_hz = float(im.get("hz") or 0.0)
                    elif im.get("connected"):
                        other_pcs.append({"collector_id": c_id, "hz": round(float(im.get("hz") or 0.0), 1)})
    except Exception:
        pass

    logs = parsed.get("log_lines") or []
    log_text = "\n".join(logs)
    saw_connect = ("已连接" in log_text) or ("已订阅" in log_text)
    saw_disconnect = ("连接断开" in log_text) or ("超时" in log_text)
    saw_not_found = ("was not found" in log_text) or ("未收到广播" in log_text)
    ble_found = bool(parsed.get("ble_found"))
    ble_rssi = parsed.get("ble_rssi")

    if live_connected and live_hz >= 20:
        code = "connected"
        level = "success"
        title = f"当前已正常连接（{live_hz:.0f} Hz）"
        detail = "项圈正在正常回传数据，无需处理。"
    elif other_pcs:
        code = "roamed"
        level = "info"
        title = "已漫游连接到其他采集电脑"
        detail = f"该项圈当前由其他电脑接收（{', '.join(x['collector_id'] + ' ' + str(x['hz']) + 'Hz' for x in other_pcs)}），说明有电且正常。"
    elif ble_found:
        code = "advertising_not_connected"
        level = "warning"
        rssi_txt = f"RSSI {ble_rssi} dBm" if ble_rssi is not None else "有信号"
        if ble_rssi is not None and ble_rssi <= -88:
            title = f"有电（扫到广播，{rssi_txt}），但信号偏弱正在重连"
            detail = "项圈有电且在发蓝牙广播，自动重连机制仍在运行；信号较弱可能是被狗压住或金属笼子遮挡，若持续连不上可尝试重启录制。"
        else:
            title = f"有电（扫到广播，{rssi_txt}），未连上/处于重连退避期"
            detail = "5 秒实扫已检测到该项圈蓝牙广播，确认不是没电！当前正在等待自动重连周期，若几分钟后仍未恢复可点「重启录制」立即触发重连。"
    elif saw_connect and saw_disconnect:
        code = "flapping"
        level = "warning"
        title = "近期反复连上又断开（疑似低电量或信号被遮挡）"
        detail = "当前 5 秒未扫到广播，但日志显示最近曾成功连上又断开。通常是电量即将耗尽导致发射功率骤降，或狗狗翻身压住项圈，建议重点观察或充电。"
    else:
        code = "no_broadcast"
        level = "error"
        title = "扫不到蓝牙广播（大概率没电 / 关机 / 超出范围）"
        detail = "5 秒实扫未发现该 MAC 的蓝牙广播，且近期日志持续未收到广播。请现场检查项圈是否没电、松脱或狗狗不在该电脑蓝牙覆盖范围内。"

    _write_json(res_path, {
        "ok": True,
        "collector_id": cid,
        "imu_label": imu_label,
        "mac": parsed.get("mac") or "",
        "ble_found": ble_found,
        "ble_rssi": ble_rssi,
        "ble_name": parsed.get("ble_name") or "",
        "ble_err": parsed.get("ble_err") or "",
        "live_connected": live_connected,
        "live_hz": round(live_hz, 1),
        "other_pcs": other_pcs,
        "verdict_code": code,
        "verdict_level": level,
        "verdict_title": title,
        "verdict_detail": detail,
        "log_lines": logs,
        "checked_at": round(time.time(), 1),
    })



STATE_FILE_HUB = HUB_DIR / "state.json"
_prev_auto_sync_nas = False


def _is_auto_sync_nas_enabled() -> bool:
    try:
        if STATE_FILE_HUB.exists():
            d = json.loads(STATE_FILE_HUB.read_text(encoding="utf-8"))
            return bool(d.get("auto_sync_nas", False))
    except Exception:
        pass
    return False


def _auto_sync_historical_days() -> None:
    """When auto_sync_nas is enabled, auto-enqueue cleanup_and_copy for completed historical days (never today)."""
    if not _is_auto_sync_nas_enabled():
        return
    try:
        if not STATUS_FILE.exists():
            return
        st = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        rows = st.get("rows") or []
    except Exception as exc:
        print(f"[host_sync_watcher] auto_sync read status failed: {exc}", flush=True)
        return

    now = time.time()
    # Newest completed historical day first (e.g., yesterday prioritized)
    hist_rows = [r for r in rows if isinstance(r, dict) and not r.get("is_today")]
    hist_rows.sort(key=lambda r: str(r.get("day_sort") or ""), reverse=True)

    for r in hist_rows:
        cid = str(r.get("collector_id") or "").strip()
        day_dir = str(r.get("day_dir") or "").strip()
        if cid not in COLLECTORS or not _RE_DAY.match(day_dir):
            continue
        missing = int(r.get("missing_files") or 0)
        mismatch = int(r.get("mismatch_files") or 0)
        cache_files = int(r.get("cache_files") or 0)
        need_copy = (missing + mismatch) > 0
        need_clean = cache_files > 0
        if not need_copy and not need_clean:
            continue

        # Skip if already running/queued or errored within last 1h
        skip = False
        with _state_lock:
            for lane in ("cleanup", "copy"):
                j = _jobs.get(f"{cid}::{day_dir}::{lane}")
                if not j:
                    continue
                jst = j.get("status")
                if jst in ("running", "queued", "pending"):
                    skip = True
                    break
                if jst == "error" and (now - float(j.get("updated_at") or 0.0)) < 3600.0:
                    skip = True
                    break
        if skip:
            continue

        if need_copy and need_clean:
            print(f"[host_sync_watcher] auto_sync_nas -> cleanup_and_copy {cid}::{day_dir} (cache={cache_files}, miss={missing})", flush=True)
            _enqueue(cid, day_dir, "cleanup", then_copy=True)
        elif need_copy:
            print(f"[host_sync_watcher] auto_sync_nas -> copy {cid}::{day_dir} (miss={missing}, mismatch={mismatch})", flush=True)
            _enqueue(cid, day_dir, "copy")
        elif need_clean:
            print(f"[host_sync_watcher] auto_sync_nas -> cleanup {cid}::{day_dir} (cache={cache_files})", flush=True)
            _enqueue(cid, day_dir, "cleanup")

def main() -> None:
    global _last_hourly_check_key
    print(f"[host_sync_watcher] starting, watching {REQ_DIR}", flush=True)
    for cid in COLLECTORS:
        for lane in LANES:
            _lane_queues[(cid, lane)] = queue.Queue()
            _lane_order[(cid, lane)] = []
            threading.Thread(target=_lane_worker, args=(cid, lane), daemon=True).start()
    # 启动恢复：如果服务重启前有正在进行/排队中的传输任务，自动续传（跳过已校验文件），绝不留僵尸进度条
    if JOBS_FILE.exists():
        try:
            prev = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
            prev_jobs = prev.get("jobs") if isinstance(prev, dict) else prev
            if isinstance(prev_jobs, list):
                for j in prev_jobs:
                    if not isinstance(j, dict):
                        continue
                    st = j.get("status")
                    cid = str(j.get("collector_id") or "")
                    day = str(j.get("day_dir") or "")
                    act = str(j.get("action") or "")
                    if st in ("running", "queued", "pending") and cid in COLLECTORS and _RE_DAY.match(day):
                        if act in ("copy", "cleanup_and_copy"):
                            print(f"[host_sync_watcher] auto-resuming interrupted job {cid}::{day}::{act}", flush=True)
                            _enqueue(cid, day, "copy")
                        elif act == "cleanup":
                            _enqueue(cid, day, "cleanup")
        except Exception as _rexc:
            print(f"[host_sync_watcher] resume check failed: {_rexc}", flush=True)

    # Initial background scan so dashboard has data right away
    threading.Thread(target=scan_all_pcs, daemon=True).start()
    while True:
        try:
            DIAG_REQ_DIR.mkdir(parents=True, exist_ok=True)
            for dp in sorted(DIAG_REQ_DIR.glob("*.json")):
                try:
                    dreq = json.loads(dp.read_text(encoding="utf-8"))
                except Exception:
                    try:
                        dp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue
                threading.Thread(target=_run_imu_diagnose, args=(dp, dreq), daemon=True).start()

            # 按文件名（毫秒时间戳）顺序同步入队，保证同机排队严格按点击先后
            for p in sorted(REQ_DIR.glob("*.json")):
                try:
                    req = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue
                _handle_request(p, req)

            _now_dt = datetime.now()
            _cur_hkey = (_now_dt.year, _now_dt.month, _now_dt.day, _now_dt.hour)
            _need_hourly = (_now_dt.minute >= 3 and _last_hourly_check_key != _cur_hkey)
            if (_need_hourly or (time.time() - _last_scan_ts >= AUTO_SCAN_INTERVAL_S)) and not _scan_busy_lock.locked():
                if _need_hourly:
                    _last_hourly_check_key = _cur_hkey
                def _guarded_scan():
                    global _last_scan_ts
                    if not _scan_busy_lock.acquire(blocking=False):
                        return
                    _last_scan_ts = time.time()
                    try:
                        scan_all_pcs()
                        _auto_sync_historical_days()
                    except Exception as _exc:
                        print(f"[host_sync_watcher] scan_all_pcs error: {_exc}", flush=True)
                    finally:
                        _last_scan_ts = time.time()
                        _scan_busy_lock.release()
                threading.Thread(target=_guarded_scan, daemon=True).start()
            _cur_auto = _is_auto_sync_nas_enabled()
            global _prev_auto_sync_nas
            if _cur_auto and not _prev_auto_sync_nas:
                print("[host_sync_watcher] auto_sync_nas toggled ON, checking historical days now...", flush=True)
                threading.Thread(target=_auto_sync_historical_days, daemon=True).start()
            _prev_auto_sync_nas = _cur_auto
        except Exception as exc:
            print(f"[host_sync_watcher] loop error: {exc}", flush=True)
        time.sleep(1.5)


if __name__ == "__main__":
    main()
