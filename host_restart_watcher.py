#!/usr/bin/env python3
"""Host-side watcher for Web UI '重启录制' requests.

Polls /home/toky/ai_data/.collector_hub/restart_req/*.json every 1.5s and
restarts the requested remote Windows collector PC over its reverse SSH tunnel.

通道自愈（2026-12-10）：
采集电脑重启/断网后，服务器上它原来那条反向通道的 sshd 会话不会马上察觉，
继续占着端口（如 2204），电脑新建的通道就绑不上，网页上的启动/重启按钮全部超时。
- 下发指令前先检测通道（连端口读 SSH 握手串），不通就自动清掉卡住的旧会话再执行；
- 后台每分钟巡检所有通道，连续 2 次不通也自动清理，并把状态写到 tunnel_status.json 给网页显示。
旧会话识别：服务器没 root 读不到 sshd 的 fd，改为对该端口打一批空连接，
看哪个 "sshd: <本用户>" 会话的 CPU 时间明显上涨；两轮都指向同一个进程才结束它，认不准就不动。
"""
from __future__ import annotations

import base64
import json
import os
import pwd
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

HUB_DIR = Path("/home/toky/ai_data/.collector_hub")
REQ_DIR = HUB_DIR / "restart_req"
REQ_DIR.mkdir(parents=True, exist_ok=True)
TUNNEL_STATUS_FILE = HUB_DIR / "tunnel_status.json"

PATROL_INTERVAL_S = 60
HEAL_COOLDOWN_S = 120
RECONNECT_WAIT_S = 60

COLLECTORS: dict[str, dict[str, str]] = {
    "bolangwang1": {
        "ssh_host": "pc1",
        "task": "WitMotionPC1",
        "workdir": r"D:\witmotion_imu",
        "bash_cmd": "FORCE=1 SITE=bolangwang1 ./record_multicam.sh --no-precheck",
        "log": "pc1_live.log",
    },
    "bolangwang2": {
        "ssh_host": "pc2",
        "task": "WitMotionPC2",
        "workdir": r"D:\witmotion_imu",
        "bash_cmd": "FORCE=1 SITE=bolangwang2 ./record_multicam.sh --no-precheck",
        "log": "pc2_live.log",
    },
    "bolangwang3": {
        "ssh_host": "pc3",
        "task": "WitMotionPC3",
        "workdir": r"D:\witmotion_imu",
        "bash_cmd": "FORCE=1 VIDEO_ONLY=0 SITE=bolangwang3 ./record_multicam.sh --no-precheck",
        "log": "pc3_live.log",
    },
    "yingpeng": {
        "ssh_host": "yingpeng",
        "task": "WitMotionYingpeng",
        "workdir": r"C:\Users\user\Downloads\witmotion_imu",
        "bash_cmd": "FORCE=1 SITE=yingpeng ./record_multicam.sh --no-precheck",
        "log": "yingpeng_live.log",
    },
}

_locks: dict[str, threading.Lock] = {k: threading.Lock() for k in COLLECTORS}
_heal_lock = threading.Lock()
_last_heal: dict[int, float] = {}
_status_lock = threading.Lock()
_ME = pwd.getpwuid(os.getuid()).pw_name


def _log(msg: str) -> None:
    print(f"[host_restart_watcher] {time.strftime('%m-%d %H:%M:%S')} {msg}", flush=True)


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _ssh(host: str, remote_cmd: str, timeout: int = 35) -> tuple[int, str]:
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


# ---------------------------------------------------------------- 通道检测与自愈

def _ssh_port(host: str) -> int | None:
    try:
        out = subprocess.run(["ssh", "-G", host], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            k, _, v = line.partition(" ")
            if k == "port":
                return int(v)
    except Exception:
        pass
    return None


def _port_listening(port: int) -> bool:
    suffix = f":{port:04X}"
    try:
        with open("/proc/net/tcp") as f:
            for line in f.readlines()[1:]:
                p = line.split()
                if p[1].endswith(suffix) and p[3] == "0A":
                    return True
    except Exception:
        pass
    return False


def _banner_ok(port: int, timeout: float = 6.0) -> bool:
    """连通道端口，能读到对面 Windows sshd 的 'SSH-' 握手串才算通。"""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
            s.settimeout(timeout)
            return s.recv(64).startswith(b"SSH-")
    except Exception:
        return False


def _tunnel_sessions() -> list[int]:
    """本用户的 'sshd: <user>' 会话进程（反向通道就是这种，不带 @pts/@notty）。"""
    uid = os.getuid()
    want = f"sshd: {_ME}"
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            if os.stat(f"/proc/{d}").st_uid != uid:
                continue
            with open(f"/proc/{d}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
        except Exception:
            continue
        if cmd == want:
            out.append(int(d))
    return out


def _cpu_ns(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/schedstat") as f:
            return int(f.read().split()[0])
    except Exception:
        return -1


def _probe_owner(port: int, pids: list[int]) -> int | None:
    """对端口打一批空连接，CPU 明显上涨且远超其他会话的那个就是占着端口的会话。"""
    if not pids:
        return None
    time.sleep(5.0)  # 等上一轮转发的尾巴处理完，免得算进基线
    t0 = {p: _cpu_ns(p) for p in pids}
    time.sleep(3.0)
    t1 = {p: _cpu_ns(p) for p in pids}
    for _ in range(300):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3) as s:
                s.sendall(b"x\n")
        except Exception:
            pass
    time.sleep(3.0)  # sshd 关闭后还会处理几秒
    t2 = {p: _cpu_ns(p) for p in pids}
    act = {p: t2[p] - t1[p] for p in pids if min(t0[p], t1[p], t2[p]) >= 0}
    idle = {p: t1[p] - t0[p] for p in act}
    if not act:
        return None
    best = max(act, key=act.get)
    second = max([act[p] for p in act if p != best] + [50_000])
    if act[best] >= 1_000_000 and act[best] >= 5 * second and act[best] >= 3 * max(idle[best], 50_000):
        return best
    return None


def _heal(port: int, why: str) -> tuple[bool, str]:
    with _heal_lock:
        if _banner_ok(port):
            return True, "通道正常"
        if not _port_listening(port):
            return False, "服务器上没有这台电脑的通道（电脑可能关机/断网，或电脑上的通道程序没运行）"
        if time.time() - _last_heal.get(port, 0.0) < HEAL_COOLDOWN_S:
            return False, "刚清理过旧连接，正在等电脑重连通道"
        pids = _tunnel_sessions()
        o1 = _probe_owner(port, pids)
        o2 = _probe_owner(port, pids) if o1 else None
        if not o1 or o1 != o2:
            _log(f"port {port} 不通（{why}），但认不准是哪个旧会话，未处理 o1={o1} o2={o2}")
            return False, "通道端口被占着但对面没响应，没能自动认出卡住的旧连接，需要管理员处理"
        if _banner_ok(port):
            return True, "通道已自行恢复"
        _last_heal[port] = time.time()
        _log(f"port {port} 通道假死（{why}），结束卡住的旧会话 sshd pid={o1}")
        try:
            os.kill(o1, signal.SIGTERM)
        except Exception as exc:
            return False, f"清理旧连接失败：{exc}"
        deadline = time.time() + RECONNECT_WAIT_S
        while time.time() < deadline:
            time.sleep(3.0)
            if _banner_ok(port):
                _log(f"port {port} 电脑已重连，通道恢复")
                return True, "已自动清理卡住的旧连接，通道已恢复"
        return False, f"已清理卡住的旧连接，但 {RECONNECT_WAIT_S} 秒内电脑没重连上通道（电脑上的通道程序可能没运行）"


def _set_tunnel_status(cid: str, ok: bool, msg: str) -> None:
    with _status_lock:
        try:
            d = json.loads(TUNNEL_STATUS_FILE.read_text(encoding="utf-8"))
            if not isinstance(d, dict):
                d = {}
        except Exception:
            d = {}
        d[cid] = {"ok": ok, "msg": msg, "checked_at": round(time.time(), 1)}
        try:
            _write_json(TUNNEL_STATUS_FILE, d)
        except Exception:
            pass


def _ensure_tunnel(cid: str, why: str) -> tuple[bool, str]:
    port = _ssh_port(COLLECTORS[cid]["ssh_host"])
    if not port:
        return True, ""  # 拿不到端口就按原逻辑直接 ssh
    if _banner_ok(port):
        _set_tunnel_status(cid, True, "正常")
        return True, ""
    ok, msg = _heal(port, why)
    _set_tunnel_status(cid, ok, "正常" if ok else msg)
    return ok, msg


_wifi_guard_checked: set[str] = set()


def _ensure_wifi_guard(cid: str) -> None:
    if cid in _wifi_guard_checked:
        return
    host = COLLECTORS[cid]["ssh_host"]
    guard_ps1 = Path("/home/toky/witmotion_imu/install_wifi_guard.ps1")
    if not guard_ps1.is_file():
        return
    rc_chk, out_chk = _ssh(
        host,
        'powershell -NoProfile -Command "if (Test-Path \'C:\\ProgramData\\witmotion_ssh_tunnel\\wifi_guard_v1.ok\') { \'ALREADY_OK\' } else { \'NEED_INSTALL\' }"',
        timeout=15,
    )
    if rc_chk != 0:
        return
    if "ALREADY_OK" in out_chk:
        _wifi_guard_checked.add(cid)
        return
    dest_dir = COLLECTORS[cid]["workdir"].replace("\\", "/")
    cp = subprocess.run(
        ["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", str(guard_ps1), f"{host}:{dest_dir}/install_wifi_guard.ps1"],
        capture_output=True,
        timeout=20,
    )
    if cp.returncode != 0:
        return
    win_ps1 = COLLECTORS[cid]["workdir"] + r"\install_wifi_guard.ps1"
    rc_ins, out_ins = _ssh(
        host,
        f'powershell -NoProfile -ExecutionPolicy Bypass -File "{win_ps1}"',
        timeout=25,
    )
    if rc_ins == 0 and "WIFI_GUARD_INSTALLED_OK" in out_ins:
        _wifi_guard_checked.add(cid)
        _log(f"{cid}: auto-installed WitMotionWifiGuard scheduled task")
    else:
        _log(f"{cid}: WitMotionWifiGuard install warning rc={rc_ins} out={out_ins[-140:]}")


def _patrol() -> None:
    fails: dict[str, int] = {}
    while True:
        for cid in COLLECTORS:
            try:
                if _locks[cid].locked():
                    continue
                port = _ssh_port(COLLECTORS[cid]["ssh_host"])
                if not port:
                    continue
                if _banner_ok(port):
                    fails[cid] = 0
                    _set_tunnel_status(cid, True, "正常")
                    try:
                        _ensure_wifi_guard(cid)
                    except Exception as gexc:
                        _log(f"wifi_guard check {cid} err: {gexc}")
                    continue
                fails[cid] = fails.get(cid, 0) + 1
                if not _port_listening(port):
                    _set_tunnel_status(cid, False, "服务器上没有这台电脑的通道（电脑可能关机/断网）")
                    continue
                if fails[cid] < 2:
                    continue
                ok, msg = _heal(port, "定时巡检连续 2 次无响应")
                _set_tunnel_status(cid, ok, "正常" if ok else msg)
                if ok:
                    fails[cid] = 0
            except Exception as exc:
                _log(f"patrol {cid} error: {exc}")
        time.sleep(PATROL_INTERVAL_S)


# ---------------------------------------------------------------- 指令执行

def _fail(req_path: Path, data: dict, msg: str) -> None:
    data["status"] = "error"
    data["finished_at"] = round(time.time(), 1)
    data["message"] = msg
    _write_json(req_path, data)


def _ssh_err(prefix: str, rc: int, out: str) -> str:
    if rc == 255:
        return f"{prefix}：连不上这台电脑（ssh 失败）。{out[-120:]}"
    return f"{prefix} (rc={rc}): {out[-180:]}"


def _handle_restart(cid: str, req_path: Path, data: dict) -> None:
    lock = _locks[cid]
    if not lock.acquire(blocking=False):
        return
    try:
        cfg = COLLECTORS[cid]
        action = str(data.get("action") or "restart").strip().lower()
        data["status"] = "running"
        data["started_at"] = round(time.time(), 1)
        data["message"] = "正在检查远程控制通道..."
        _write_json(req_path, data)

        ok, why = _ensure_tunnel(cid, "下发指令前检测")
        if not ok:
            _fail(req_path, data, f"指令没能发到电脑：{why}。录制如果本来在跑不受影响")
            return
        if why:
            _log(f"{cid}: {why}")

        data["message"] = "正在停止录制进程..."
        _write_json(req_path, data)

        stop_ps = (
            f'powershell -NoProfile -Command "'
            f'Stop-ScheduledTask -TaskName \'{cfg["task"]}\' -ErrorAction SilentlyContinue; '
            f'Start-Sleep -Seconds 1; '
            f'Get-CimInstance Win32_Process | Where-Object {{ $_.Name -in @(\'python.exe\',\'ffmpeg.exe\') -or ($_.Name -eq \'bash.exe\' -and $_.CommandLine -like \'*record_multicam*\') }} '
            f'| ForEach-Object {{ taskkill /F /T /PID $_.ProcessId 2>$null | Out-Null }}; '
            f'Start-Sleep -Seconds 1; '
            f'Stop-Service FrameServer -Force -ErrorAction SilentlyContinue; '
            f'Start-Sleep -Seconds 1; '
            f'Start-Service FrameServer -ErrorAction SilentlyContinue; '
            f'Start-Sleep -Seconds 1; '
            f'Write-Output STOPPED_OK'
            f'"'
        )
        rc_stop, out_stop = _ssh(cfg["ssh_host"], stop_ps, timeout=25)
        if action == "stop":
            if rc_stop == 0 or "STOPPED_OK" in out_stop:
                data["status"] = "done"
                data["finished_at"] = round(time.time(), 1)
                data["message"] = "录制已关闭（可随时点击启动恢复）"
                _write_json(req_path, data)
            else:
                _fail(req_path, data, _ssh_err("关闭失败", rc_stop, out_stop))
            return
        if rc_stop == 255 and "STOPPED_OK" not in out_stop:
            _fail(req_path, data, _ssh_err("启动失败", rc_stop, out_stop))
            return

        time.sleep(2.0)

        # 自动同步最新核心采集 Python 脚本（不含正在运行可能锁定的 .sh），彻底杜绝各采集机脚本版本漂移
        data["message"] = "正在同步最新采集脚本..."
        _write_json(req_path, data)
        try:
            src_dir = Path("/home/toky/witmotion_imu")
            sync_files = [
                str(src_dir / fn)
                for fn in (
                    "imu_camera_sync_multicam.py",
                    "imu_camera_sync_multi.py",
                    "imu_camera_sync.py",
                    "ble_utils.py",
                    "bt_adapter_reset.py",
                    "wit_parse.py",
                    "roam_client.py",
                    "preview_wall.py",
                    "launch_record.ps1",
                    "install_wifi_guard.ps1",
                )
                if (src_dir / fn).exists()
            ]
            dest_posix = cfg["workdir"].replace("\\", "/")
            if sync_files:
                subprocess.run(
                    ["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *sync_files, f'{cfg["ssh_host"]}:{dest_posix}/'],
                    capture_output=True,
                    timeout=25,
                )
        except Exception as sync_exc:
            _log(f"{cid}: auto-sync scripts warning: {sync_exc}")

        # 注意：普通重启录制绝不主动执行 IOCTL_USB_HUB_CYCLE_PORT！
        # 实测在主板/延长线 FE1.1s (VID_1A40&PID_0101) Hub 下对健康相机做软端口复位，
        # 反而会把正常相机打进 Windows 326s Kernel-PnP Driver Watchdog 枚举卡死循环。
        if bool(data.get("usb_reset")):
            wd = cfg["workdir"]
            py_usb = (
                f"import sys; sys.path.insert(0, r'{wd}'); "
                "import imu_camera_sync_multicam as m; "
                "links = m._enum_msmf_video_symlinks() or []; "
                "res = [m._win_cycle_camera_usb_port(lk.split('#')[2] if lk.count('#')>=2 else '', allow_single_fallback=(len(links)==1)) for lk in links]; "
                "print('USB_CYCLE:', res)"
            )
            ps_usb_script = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
                f"& '{wd}\\.tools\\miniconda3\\python.exe' -c \"{py_usb}\"\n"
            )
            enc_usb = base64.b64encode(ps_usb_script.encode("utf-16le")).decode("ascii")
            rc_u, out_u = _ssh(cfg["ssh_host"], f"powershell -NoProfile -EncodedCommand {enc_usb}", timeout=20)
            _log(f"{cid}: usb port reset rc={rc_u} out={out_u[-160:]}")
            time.sleep(2.5)

        data["message"] = "正在拉起新录制进程..."
        _write_json(req_path, data)

        start_ps = (
            f'powershell -NoProfile -ExecutionPolicy Bypass '
            f'-File {cfg["workdir"]}\\launch_record.ps1 '
            f'-TaskName {cfg["task"]} '
            f'-WorkDir {cfg["workdir"]} '
            f'-BashCmd "{cfg["bash_cmd"]}" '
            f'-LogName {cfg["log"]}'
        )
        rc, out = _ssh(cfg["ssh_host"], start_ps, timeout=35)
        if rc == 0 or "STARTED" in out:
            data["status"] = "done"
            data["finished_at"] = round(time.time(), 1)
            data["message"] = "重启指令已执行，等待心跳恢复"
            _write_json(req_path, data)
        else:
            _fail(req_path, data, _ssh_err("启动失败", rc, out))
    except Exception as exc:
        try:
            _fail(req_path, data, f"执行异常: {exc}")
        except Exception:
            pass
    finally:
        lock.release()


def main() -> None:
    _log(f"watching {REQ_DIR}; tunnel patrol every {PATROL_INTERVAL_S}s")
    threading.Thread(target=_patrol, daemon=True).start()
    while True:
        try:
            for p in sorted(REQ_DIR.glob("*.json")):
                cid = p.stem
                if cid not in COLLECTORS or _locks[cid].locked():
                    continue
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if data.get("status") == "pending":
                    threading.Thread(
                        target=_handle_restart,
                        args=(cid, p, data),
                        daemon=True,
                    ).start()
        except Exception as exc:
            _log(f"loop error: {exc}")
        time.sleep(1.5)


if __name__ == "__main__":
    main()
