# -*- coding: utf-8 -*-
"""
多个摄像头 + 多个 IMU 设备 同步采集脚本
==========================================

在 imu_camera_sync_multi.py（一个摄像头+多IMU）的基础上再扩展一维：支持
同时开多路摄像头，每路摄像头独立写视频，所有摄像头 + 所有 IMU 设备共用
同一份"每帧一行"的组合 CSV（同一时刻抓取所有摄像头的画面 + 匹配所有 IMU
设备最近的样本）。

功能已跟 imu_camera_sync.py / imu_camera_sync_multi.py 对齐：--loop /
--resample-hz / --probe / --resample-only 全部支持。

用法:
    # 2个摄像头 + 2个IMU设备
    python imu_camera_sync_multicam.py --camera 0 --camera 1 \\
        --imu wit=WTSDCL --imu hicc=EA:CB:3E:CF:00:1A --duration 60

    # 探测硬件能力：每路摄像头 + 每个 IMU 设备实际输出频率
    python imu_camera_sync_multicam.py --camera 0 --camera 1 \\
        --imu wit=WTSDCL --imu hicc=EA:CB:3E:CF:00:1A --probe

    # 每个设备降采样到16Hz，只保留降采样版文件，循环录制每段3分钟
    python imu_camera_sync_multicam.py --camera 0 --camera 1 \\
        --imu wit=WTSDCL --imu hicc=EA:CB:3E:CF:00:1A \\
        --duration 180 --resample-hz 16 --resample-only --loop

--camera 可重复传，第一个对应 cam1，第二个对应 cam2，以此类推。
--imu 用法跟 imu_camera_sync_multi.py 完全一样（type=标识，可重复传）。

输出:
    {base}_cam1_raw.mp4, {base}_cam2_raw.mp4... 每路摄像头各自的原始视频（VFR，含叠加信息，
                                                跟 {base}_imu1_raw.csv 等同名后缀"_raw"风格一致）
    {base}.csv                                 每个"tick"一行：timestamp, imu1_acc_x...
                                                （所有 IMU 设备的 acc/gyro，按 --imu 顺序）
    {base}_meta.csv                            每行的对齐信息：各摄像头的 fps，各IMU设备的
                                                lag_ms/missing/hz
    {base}_imu1_raw.csv, {base}_imu2_raw.csv... 各 IMU 设备的原始全量流水
    {base}_cam1_imu1_resampled{HZ}hz.mp4/.csv...  每路摄像头 x 每个设备的降采样配对文件
                                                （--resample-hz 指定目标频率，默认25）
"""

import log_setup
import argparse
import csv
import os
import re
import shutil
import sys
import threading
import time
from datetime import datetime, timedelta

try:
    import cv2
except ImportError:
    print('缺少 opencv-python，请先安装: pip install opencv-python')
    sys.exit(1)

from imu_camera_sync import (
    _FfmpegVfrSink, _Cv2CfrSink, _measure_actual_fps, probe_camera, resample_raw_imu, open_camera,
    write_anchored_raw_csv,
)
from imu_camera_sync_multi import (
    ImuDevice, ble_thread_main, parse_imu_spec, precheck_devices, stop_event, _new_sample_event, RAW_CSV_HEADER,
)
import preview_wall


def _fmt_duration(secs: float) -> str:
    secs = int(secs)
    if secs < 60:
        return f'{secs}s'
    if secs < 3600:
        return f'{secs // 60}m{secs % 60:02d}s'
    return f'{secs // 3600}h{(secs % 3600) // 60:02d}m'



def _win_cycle_camera_usb_port(hwid: str = '', allow_single_fallback: bool = False) -> tuple[bool, str]:
    """仅重置指定离线摄像头自身所在的单个 USB Hub 端口（IOCTL_USB_HUB_CYCLE_PORT）。

    安全边界：
    - 仅从已匹配的摄像头符号链接（MI_00）向上追溯其自身 USB Composite Device 的 Port_#N 与父级 Hub；
    - 绝不调用可能阻塞内核 PnP 锁的 pnputil，绝不触碰网卡/蓝牙（VID_0BDA）或其它在录相机端口；
    - 注意：普通主板与延长线中继 Hub 不支持切断 +5V VBUS（wHubChar powerSwitchMode=0），
      因此能自动恢复 USB 链路瞬断/UVC 协议栈卡死，但若相机 SoC 固件彻底死锁仍需物理拔插断 5V 电。
    """
    if sys.platform != 'win32':
        return False, 'non-win32'
    try:
        import ctypes
        import re
        from ctypes import wintypes

        links = _enum_msmf_video_symlinks() or []
        if not links:
            return False, '当前系统未枚举到任何 UVC 摄像头符号链接'

        target_link = None
        hw = (hwid or '').strip().lower()
        if hw:
            for lk in links:
                if hw in lk.lower():
                    target_link = lk
                    break
        elif allow_single_fallback and len(links) == 1:
            target_link = links[0]

        if not target_link:
            return False, '未能唯一锁定目标摄像头符号链接（跳过端口复位以防误伤邻近机位）'

        # Parse "\\?\usb#vid_2bdf&pid_0289&mi_00#6&18e21d43&0&0000#{guid}\global"
        raw = target_link
        if raw.startswith('\\\\?\\'):
            raw = raw[4:]
        parts = raw.split('#')
        if len(parts) < 3 or not parts[0].lower().startswith('usb'):
            return False, f'非 USB UVC 路径: {target_link}'
        cam_inst = f"{parts[0]}\\{parts[1]}\\{parts[2]}".upper()
        if 'VID_0BDA' in cam_inst:
            return False, '安全拦截：跳过无线网卡/蓝牙复合设备 VID_0BDA'

        cfg = ctypes.WinDLL('CfgMgr32.dll', use_last_error=True)
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)

        devinst = wintypes.DWORD(0)
        if cfg.CM_Locate_DevNodeW(ctypes.byref(devinst), ctypes.c_wchar_p(cam_inst), 0) != 0:
            return False, f'CM_Locate_DevNodeW 失败: {cam_inst}'

        # 若是复合设备子接口 (&MI_xx)，向上取其 USB Composite Device 父节点；否则自身即 USB 设备节点
        usb_node = devinst
        if '&MI_' in cam_inst:
            parent_node = wintypes.DWORD(0)
            if cfg.CM_Get_Parent(ctypes.byref(parent_node), devinst, 0) != 0:
                return False, f'获取复合父节点失败: {cam_inst}'
            usb_node = parent_node

        # 读取 CM_DRP_LOCATION_INFORMATION (0x0000000E) -> "Port_#0003.Hub_#0004"
        reg_type = wintypes.ULONG(0)
        loc_buf = ctypes.create_unicode_buffer(256)
        loc_len = wintypes.ULONG(ctypes.sizeof(loc_buf))
        if cfg.CM_Get_DevNode_Registry_PropertyW(
            usb_node, 0x0000000E, ctypes.byref(reg_type), loc_buf, ctypes.byref(loc_len), 0
        ) != 0:
            return False, '读取 USB 端口 LocationInformation 失败'
        m_port = re.search(r'Port_#0*(\d+)', loc_buf.value)
        if not m_port:
            return False, f'解析端口号失败: {loc_buf.value!r}'
        port_num = int(m_port.group(1))

        # 再向上一级获取直接父级 USB Hub 实例 ID
        hub_node = wintypes.DWORD(0)
        if cfg.CM_Get_Parent(ctypes.byref(hub_node), usb_node, 0) != 0:
            return False, '获取父级 USB Hub 节点失败'
        hub_id_buf = ctypes.create_unicode_buffer(256)
        if cfg.CM_Get_Device_IDW(hub_node, hub_id_buf, 256, 0) != 0:
            return False, '读取父级 USB Hub ID 失败'
        hub_inst = hub_id_buf.value
        if not hub_inst.upper().startswith('USB\\'):
            return False, f'父节点非标准 USB Hub: {hub_inst}'

        hub_dev_path = '\\\\.\\' + hub_inst.replace('\\', '#') + '#{f18a0e88-c30c-11d0-8815-00a0c906bed8}'
        h = k32.CreateFileW(hub_dev_path, 0xC0000000, 3, None, 3, 0, None)
        if h in (-1, 0xFFFFFFFFFFFFFFFF):
            return False, f'打开 Hub 句柄失败 (err={ctypes.get_last_error()}): {hub_inst}'

        class _USB_CYCLE_PORT_PARAMS(ctypes.Structure):
            _fields_ = [('ConnectionIndex', wintypes.ULONG), ('StatusReturned', wintypes.ULONG)]

        params = _USB_CYCLE_PORT_PARAMS(port_num, 0)
        rb = wintypes.DWORD(0)
        # IOCTL_USB_HUB_CYCLE_PORT = 0x00220444
        ok = k32.DeviceIoControl(
            h, 0x00220444, ctypes.byref(params), ctypes.sizeof(params),
            ctypes.byref(params), ctypes.sizeof(params), ctypes.byref(rb), None
        )
        err = ctypes.get_last_error()
        k32.CloseHandle(h)
        if not ok:
            return False, f'IOCTL_USB_HUB_CYCLE_PORT 失败 (err={err}, status={params.StatusReturned})'
        return True, f'{hub_inst} Port #{port_num}'
    except Exception as exc:  # noqa: BLE001
        return False, f'异常: {exc}'


def _enum_msmf_video_symlinks() -> list[str] | None:
    """直接用 ctypes 调用 Windows Media Foundation 的 MFEnumDeviceSources，
    与 OpenCV CAP_MSMF 底层枚举顺序 100% 一致，零第三方依赖、不碰 WinRT/asyncio。"""
    if not sys.platform.startswith('win'):
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ('Data1', wintypes.DWORD),
                ('Data2', wintypes.WORD),
                ('Data3', wintypes.WORD),
                ('Data4', ctypes.c_ubyte * 8),
            ]
            def __init__(self, d1, d2, d3, *d4):
                super().__init__(d1, d2, d3, (ctypes.c_ubyte * 8)(*d4))

        mf_source_type = _GUID(0xc60ac5fe, 0x252a, 0x478f, 0xa0, 0xef, 0xbc, 0x8f, 0xa5, 0xf7, 0xca, 0xd3)
        mf_vidcap_guid = _GUID(0x8ac3587a, 0x4ae7, 0x42d8, 0x99, 0xe0, 0x0a, 0x60, 0x13, 0xee, 0xf9, 0x0f)
        mf_sym_link    = _GUID(0x58f0aad8, 0x22bf, 0x4f8a, 0xbb, 0x3d, 0xd2, 0xc4, 0x97, 0x8c, 0x6e, 0x2f)

        ole32 = ctypes.windll.ole32
        mfplat = ctypes.windll.mfplat
        mf = ctypes.windll.mf

        if mfplat.MFStartup(0x00020070, 0) < 0:
            return None
        attrs = ctypes.c_void_p()
        if mfplat.MFCreateAttributes(ctypes.byref(attrs), 1) != 0 or not attrs.value:
            return None
        vt = ctypes.cast(ctypes.cast(attrs, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        set_guid = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(_GUID))(vt[24])
        attr_release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vt[2])
        if set_guid(attrs, ctypes.byref(mf_source_type), ctypes.byref(mf_vidcap_guid)) != 0:
            attr_release(attrs)
            return None

        pp_devs = ctypes.POINTER(ctypes.c_void_p)()
        count = wintypes.UINT(0)
        hr = mf.MFEnumDeviceSources(attrs, ctypes.byref(pp_devs), ctypes.byref(count))
        attr_release(attrs)
        if hr != 0:
            return None

        out: list[str] = []
        for i in range(count.value):
            dev = pp_devs[i]
            dvt = ctypes.cast(ctypes.cast(dev, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
            get_str = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID),
                ctypes.POINTER(ctypes.c_wchar_p), ctypes.POINTER(wintypes.UINT)
            )(dvt[13])
            dev_release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(dvt[2])
            s = ctypes.c_wchar_p()
            cch = wintypes.UINT(0)
            if get_str(dev, ctypes.byref(mf_sym_link), ctypes.byref(s), ctypes.byref(cch)) == 0 and s.value:
                out.append(s.value)
                ole32.CoTaskMemFree(s)
            else:
                out.append('')
            dev_release(dev)
        if pp_devs:
            ole32.CoTaskMemFree(pp_devs)
        return out
    except Exception:
        return None


def _resolve_win_camera_index(hwid: str) -> tuple[int | None, bool]:
    """在 Windows 上按硬件实例子串（如 '18e21d43'）动态反查当前 MSMF 视频设备序号。"""
    if not hwid or not sys.platform.startswith('win'):
        return None, False
    links = _enum_msmf_video_symlinks()
    if links is None:
        return None, False
    needle = hwid.strip().lower()
    for idx, dev_id in enumerate(links):
        if needle in dev_id.lower():
            return idx, True
    return None, True


def _plan_win_camera_indices(specs: list[tuple[str, int, str]], links: list[str] | None) -> list[tuple[int | None, str]]:
    """多路摄像头启动时统一分配 MSMF 序号：
    specs = [(label, fallback_idx, hwid), ...]
    返回 [(chosen_idx_or_None, reason), ...]
      - 第一轮：有 hwid 且能匹配到当前系统设备的，严格按 hwid 精确绑定（绝不串房间）；
      - 第二轮：hwid 没找到（比如现场换了 USB 口导致 Windows 重新分配了实例 ID），
        从尚未被其它路占用的剩余设备里自动接管一个，避免摄像头明明是好的却一直红屏；
        若已没有剩余设备，则返回 None（确实拔掉了，不去抢别的房间）。
    """
    n = len(specs)
    if links is None:
        return [(idx, 'fallback') for _, idx, _ in specs]
    results: list[tuple[int | None, str]] = [(None, 'missing') for _ in range(n)]
    used: set[int] = set()

    # Pass 1: exact hwid match
    for i, (_lbl, _idx, hwid) in enumerate(specs):
        hw = (hwid or '').strip().lower()
        if not hw:
            continue
        for dev_idx, dev_id in enumerate(links):
            if dev_idx in used:
                continue
            if hw in dev_id.lower():
                results[i] = (dev_idx, 'hwid')
                used.add(dev_idx)
                break

    # Pass 2: cameras without hwid or whose hwid vanished (port swap) claim remaining unclaimed devices
    for i, (_lbl, fallback_idx, hwid) in enumerate(specs):
        if results[i][0] is not None:
            continue
        avail = [dev_idx for dev_idx in range(len(links)) if dev_idx not in used]
        if not avail:
            continue
        pick = fallback_idx if fallback_idx in avail else avail[0]
        results[i] = (pick, 'reassigned' if (hwid or '').strip() else 'fallback')
        used.add(pick)
    return results


class CameraStream:
    """一路摄像头的独立状态：VideoCapture、视频写入、fps 统计。"""

    def __init__(self, index: int, label: str, width: int, height: int, target_fps: int,
                 backend: str = 'auto', fourcc: str = 'MJPG', autofocus=None, auto_wb=None,
                 capture_width: int = 0, capture_height: int = 0, show_settings_dialog: bool = False,
                 rotate: int = 0, hwid: str = '', pre_resolved: tuple[int | None, str] | None = None):
        self.index = index
        self.hwid = (hwid or '').strip()
        self._peers: list = []
        self.label = label
        # 画面旋转角（0/90/180/270）。吊在天花板上那路是倒着装的，不转过来人看着
        # 别扭，标注时判断方向（狗往哪边走、爪子往哪儿挠）更容易出错。
        # 转在采集这一步而不是事后：录进视频的就是转好的，后面所有环节
        # （标注、AI 推理、导出）看到的都一致，不用各自记得再转一次。
        self.rotate = rotate % 360
        self._rot_code = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180,
                          270: cv2.ROTATE_90_COUNTERCLOCKWISE}.get(self.rotate)
        # 采集分辨率（比如广角摄像头的原生2K）跟最终输出分辨率分开：直接向驱动
        # 请求较低分辨率时，很多广角摄像头给的是传感器中间裁切出来的一小块画面
        # （视野变窄），不是完整画幅等比缩小；按原生高分辨率采集、软件缩放到
        # 输出分辨率，才能保住完整广角视野。不指定 capture_width/height 时
        # 两者相同，行为和之前完全一样。
        self.actual_w, self.actual_h = width, height  # 最终输出/写入视频的分辨率
        # 重连时要用同一套参数重新 open_camera，全部记下来
        self._open_kwargs = dict(index=index, width=capture_width or width, height=capture_height or height,
                                 fps=target_fps, backend=backend, fourcc=fourcc, autofocus=autofocus,
                                 auto_wb=auto_wb, show_settings_dialog=False)
        # 重连保持与启动同一后端（Windows 默认 MSMF）：
        # 实测同一台机器上 3 个同型号 UVC 摄像头在 MSMF 与 DSHOW 下的枚举序号不一致
        # （例如 MSMF 的 index=2 对应 cam5，而 DSHOW 的 index=2 对应已在录制的 cam6），
        # 切 DSHOW 既会因撞上在用设备永远重连失败，也会把房间号录串。
        # 段错误风险已由"仅在 _reader 线程自身退出并 release 旧 cap（_reader_dead）后才重开"规避。
        self._retry_kwargs = dict(self._open_kwargs)
        self._reconnect_lock = threading.Lock()
        self._reconnect_thread: threading.Thread | None = None
        self._reconnect_result = None
        self._reconnect_attempts = 0
        self._usb_cycled_warned = False
        self._closed = False
        self.last_frame = None
        open_idx = index
        hwid_missing = False
        if pre_resolved is not None:
            r_idx, r_why = pre_resolved
            if r_idx is None:
                hwid_missing = True
                print(f'{label}: 未找到硬件 ID {self.hwid!r}，且当前没有多余未占用摄像头（等待插回/重连）', flush=True)
            else:
                if r_why == 'reassigned':
                    print(f'⚠ {label}: 硬件 ID {self.hwid!r} 未找到（可能换了 USB 口），已自动接管剩余未占用设备序号 {r_idx}（若与隔壁房间反了请在看板点「画面对换」）',
                          flush=True)
                elif r_why == 'hwid' and r_idx != index:
                    print(f'{label}: 按硬件 ID {self.hwid!r} 自动修正设备序号 {index} → {r_idx}（防串房间）',
                          flush=True)
                open_idx = r_idx
                self.index = r_idx
                self._open_kwargs['index'] = r_idx
                self._retry_kwargs['index'] = r_idx
        elif self.hwid:
            resolved_idx, supported = _resolve_win_camera_index(self.hwid)
            if supported:
                if resolved_idx is None:
                    hwid_missing = True
                    print(f'{label}: 未在系统中找到硬件 ID 含 {self.hwid!r} 的摄像头（不误开其它序号）', flush=True)
                else:
                    if resolved_idx != index:
                        print(f'{label}: 按硬件 ID {self.hwid!r} 自动修正设备序号 {index} → {resolved_idx}（防串房间）',
                              flush=True)
                    open_idx = resolved_idx
                    self.index = resolved_idx
                    self._open_kwargs['index'] = resolved_idx
                    self._retry_kwargs['index'] = resolved_idx
        if hwid_missing:
            self.cap = cv2.VideoCapture()
            opened = False
        else:
            # 开之前先报一声，而且立刻刷出去。
            print(f'{label}: 正在打开（设备 {open_idx}，{self._open_kwargs["width"]}x'
                  f'{self._open_kwargs["height"]} {backend}）...', flush=True)
            self.cap = open_camera(**{**self._open_kwargs, 'show_settings_dialog': show_settings_dialog})
            opened = self.cap.isOpened()
        primed_frame = None
        if opened:
            self._after_open()
            # 启动时先试读几帧把该路 MJPG 流真正锁定下来，再开下一路摄像头，
            # 避免 3 路同时处于未出帧的半初始化状态争抢 FrameServer / USB 带宽
            for _ in range(5):
                ret, fr = self.cap.read()
                if ret and fr is not None:
                    primed_frame = fr
                    break
                time.sleep(0.05)
            if primed_frame is None:
                print(f'{label}: 首次打开未读到帧，释放后隔 0.6s 重试一次...', flush=True)
                try:
                    self.cap.release()
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.6)
                self.cap = open_camera(**self._open_kwargs)
                opened = self.cap.isOpened()
                if opened:
                    self._after_open()
                    for _ in range(5):
                        ret, fr = self.cap.read()
                        if ret and fr is not None:
                            primed_frame = fr
                            break
                        time.sleep(0.05)
                    if primed_frame is None:
                        opened = False
        if not opened:
            try:
                self.cap.release()
            except Exception:  # noqa: BLE001
                pass
            self.need_resize = False
        # 转 90/270 之后宽高对调。不改这两个值的话，ffmpeg 按原尺寸开管道、实际
        # 喂进去的是转置过的帧，画面会撕成斜条纹——而且不报错。
        if self.rotate in (90, 270):
            self.actual_w, self.actual_h = self.actual_h, self.actual_w
        self.video_writer = None
        self.ts_window: list[float] = []
        # 断联/重连状态：某一路摄像头中途掉了（USB 松了、供电不稳、驱动挂了）不能
        # 把整个采集停掉——其它摄像头和 IMU 还好好的。掉了的这一路写占位黑帧
        # 顶住（保证视频帧数 == 组合CSV行数，对齐关系不乱），后台按间隔尝试重新
        # 打开，连回来了就无缝接着录。连续读失败 FAIL_STREAK_TO_DOWN 次才算掉线，
        # 偶尔一帧读不到不算。
        self.down = False
        self.fail_streak = 0
        self.down_since: float | None = None
        self.next_retry = 0.0
        # 重连间隔指数退避 5s→10s→…封顶 RETRY_MAX_INTERVAL：真松了要人去插回来的话
        # 可能一断就是一天，每 5s 反复 open_camera 一整天既白耗 CPU，Windows 上还
        # 可能把摄像头驱动栈折腾出问题；连上一次就重置回 5s
        self.retry_interval = self.RETRY_MIN_INTERVAL
        if primed_frame is not None:
            if self.need_resize:
                primed_frame = cv2.resize(primed_frame, (self.actual_w, self.actual_h))
            if self._rot_code is not None:
                primed_frame = cv2.rotate(primed_frame, self._rot_code)
            self.last_frame = primed_frame
        self.dropped_ticks = 0  # 这一段里写了多少个占位帧，结束时汇报
        self.last_down_report = 0.0
        # 主循环是否已经进入"后台读取线程"阶段。预热阶段还要在主线程同步量 fps，
        # 这时重连成功也不能起读取线程（否则两端同时 grab 同一个句柄）
        self._reader_started = False
        if not opened:
            # 启动时这一路就打不开（线松了、接口没插好、编号变了）不再让整个
            # 录制退出：其它摄像头和 IMU 照常录，这一路写占位帧并按退避重连，
            # 插回去以后自动接上
            self._enter_down(time.time(), f'启动时打不开（设备 {index}）')
            print(f'  （先录其它路；确认设备存在：设备管理器 → 照相机，或先只开前几路 CAMS="0 1"）',
                  flush=True)

    FAIL_STREAK_TO_DOWN = 50    # 仅同步预热阶段使用（~2s）；起后台读取线程后统一以 DOWN_AFTER_SEC 为准
    DOWN_AFTER_SEC = 5.0        # 读取线程连续这么多秒抓不到帧就退出，交给主线程重连
    RETRY_MIN_INTERVAL = 5.0
    RETRY_MAX_INTERVAL = 60.0
    DOWN_REPORT_INTERVAL = 60.0  # 断联期间每隔这么久在终端提醒一次

    def down_seconds(self, now: float) -> float:
        return now - self.down_since if self.down and self.down_since is not None else 0.0

    def _after_open(self):
        driver_w = int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        driver_h = int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        self.need_resize = (driver_w, driver_h) != (self.actual_w, self.actual_h)
        if self.need_resize:
            print(f'{self.label}: 采集 {driver_w}x{driver_h} → 缩放输出 {self.actual_w}x{self.actual_h}')

    def start_reader(self):
        """
        起一个后台线程一直读这路摄像头，主循环只取"最新的一帧"。

        为什么必须这样：cap.read() 会阻塞等下一帧到来。六路串行读，就是六次等待
        叠加——现场实测每个 tick 光"读摄像头"就 90ms，占了 144ms 总耗时的 62%，
        帧率被压到 7fps（目标 25）。而这 90ms 不是 CPU 在算，纯粹是在排队等。

        还有个更隐蔽的后果：串行读意味着同一个 tick 里 cam1 和 cam6 的画面差了
        将近 90ms。多机位同步采集的意义就在于"同一时刻各个角度"，差 90ms 等于
        这个前提本身不成立。各读各的之后，每路都是自己最新的一帧，偏差降到
        一帧以内。

        **这个 cam 的 VideoCapture 归读取线程独占**：打开它的是主线程，但只有
        这个线程会 grab/retrieve，也只由它自己在退出时 release。反过来做（主线程
        释放一个别的线程正在 grab 的 cap）在 Windows MSMF 上会段错误——设备被拔掉
        时回调还在飞，释放后回调写进已释放的内存，整个进程直接没。
        """
        self._reader_started = True
        if self.down or not self.cap.isOpened():
            # 启动或预热期已断联：确保释放坏句柄、不起线程，交由主循环后台重连
            try:
                self.cap.release()
            except Exception:  # noqa: BLE001
                pass
            self._reader = None
            self._latest = (False, None)
            self._reader_dead = threading.Event()
            self._reader_dead.set()
            return
        self._latest = (True, self.last_frame) if self.last_frame is not None else (False, None)
        self._latest_lock = threading.Lock()
        self._reader_stop = threading.Event()
        # 读取线程自己退出了（连续抓不到帧 / 被要求停），主线程据此判定断联并重连。
        # 用 Event 而不是 join 判断，是为了让主循环每 tick 都能无阻塞地看它一眼
        self._reader_dead = threading.Event()
        self._reader_cap = self.cap     # 线程独占；主线程不再碰它
        # 主循环取走上一帧后才解下一帧。初值 set：先解一帧出来垫底
        self._want = threading.Event()
        self._want.set()
        self._reader = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader.start()

    def stop_reader(self):
        reader = getattr(self, '_reader', None)
        if reader is not None:
            self._reader_stop.set()
            reader.join(timeout=2.0)
            if reader.is_alive():
                # 线程卡在驱动里（设备掉线时 grab 偶尔不退）。这时候千万不能把
                # self._reader 置空、更不能由主线程去 release cap——它还在用
                print(f'{self.label}: 读取线程 2s 内没退出（可能卡在驱动里），'
                      f'不释放 cap，避免段错误', flush=True)
                return
            self._reader = None

    def _reader_loop(self):
        """
        grab() 一直抓（便宜，不解码），只在主循环真要用时才 retrieve() 解一帧。

        第一版是无脑 cap.read() 全速跑，结果比串行读还糟：read() = grab + 解码，
        六路各按摄像头的 30fps 解 MJPEG 就是 180 帧/秒，而主循环只消费得了 8 帧/秒
        ——95% 解出来直接扔，白烧的 CPU 正好从主循环身上抢走。现场表现是
        "读摄像头"从 90ms 降到 3ms，但"画叠加"从 23 涨到 47、"写给ffmpeg"从 15
        涨到 36，总时间几乎没变。

        原来串行读时反而没这问题：没被读走的帧驱动直接丢，压根不解码。
        所以这里要把这个特性显式做出来——grab 保持画面新鲜，retrieve 按需。

        连续抓不到帧超过 DOWN_AFTER_SEC 秒就自己收尾退出（在**本线程里** release
        自己独占的 cap），把"这一路断了"交给主线程处理：主线程换个后端重新打开，
        再起一个新的读取线程。这样无论驱动怎么坏，native 层的句柄都不存在
        "这边还在用、那边已经被释放"的窗口。
        """
        cap = self._reader_cap
        fail_since = None
        try:
            while not self._reader_stop.is_set():
                try:
                    ok = cap.grab()
                except Exception:  # noqa: BLE001 驱动层什么都可能抛
                    ok = False
                if not ok:
                    now = time.monotonic()
                    if fail_since is None:
                        fail_since = now
                    elif now - fail_since >= self.DOWN_AFTER_SEC:
                        print(f'{self.label}: 连续 {now - fail_since:.0f}s 抓不到帧，读取线程退出，'
                              f'改由主线程重连', flush=True)
                        with self._latest_lock:
                            self._latest = (False, None)
                        break
                    # 偶发丢 1~2 帧时保留上一帧，不要立刻把 _latest 清成 False，
                    # 避免主循环 3 个 tick（120ms）就误判掉线把正常摄像头锁死
                    time.sleep(0.02)
                    continue
                fail_since = None
                if not self._want.is_set():
                    continue        # 主循环还没消费上一帧，这一帧不解码，直接扔
                try:
                    ret, frame = cap.retrieve()
                except Exception:  # noqa: BLE001
                    ret, frame = False, None
                if ret and self.need_resize:
                    frame = cv2.resize(frame, (self.actual_w, self.actual_h))
                if ret and self._rot_code is not None:
                    frame = cv2.rotate(frame, self._rot_code)
                with self._latest_lock:
                    self._latest = (ret, frame)
                self._want.clear()
        finally:
            try:
                cap.release()
            except Exception:  # noqa: BLE001
                pass
            self._reader_cap = None
            self._reader_dead.set()

    def read(self):
        if getattr(self, '_reader', None) is None:
            # 没起读取线程（比如 --probe、预热）时保持原来的同步行为
            ret, frame = self.cap.read()
            if ret and self.need_resize:
                frame = cv2.resize(frame, (self.actual_w, self.actual_h))
            if ret and self._rot_code is not None:
                frame = cv2.rotate(frame, self._rot_code)
            return ret, frame
        with self._latest_lock:
            latest = self._latest
        self._want.set()          # 取走了，可以解下一帧
        return latest

    def _placeholder(self, now: float):
        """掉线期间的占位帧：黑底 + 提示文字，写进视频保持帧数对齐，画面上也一眼能看出这路断了。"""
        import numpy as np
        frame = np.zeros((self.actual_h, self.actual_w, 3), dtype=np.uint8)
        for i, text in enumerate((f'{self.label} DISCONNECTED', f'reconnecting... {_fmt_duration(self.down_seconds(now))}')):
            pos = (20, self.actual_h // 2 - 20 + i * 40)
            cv2.putText(frame, text, pos, cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 0), 4, cv2.LINE_AA)
            cv2.putText(frame, text, pos, cv2.FONT_HERSHEY_SIMPLEX, 1.0, (80, 80, 255), 2, cv2.LINE_AA)
        return frame

    def _reconnect_worker(self, kwargs: dict):
        cap = None
        try:
            if self.hwid:
                links = _enum_msmf_video_symlinks()
                if links is not None:
                    needle = self.hwid.strip().lower()
                    matched = next((i for i, d in enumerate(links) if needle in d.lower()), None)
                    if matched is None:
                        # 换了 USB 口导致旧 ID 找不到：自动接管未被其它在线摄像头占用的剩余设备
                        busy = {p.index for p in self._peers if p is not self and not p.down}
                        avail = [i for i in range(len(links)) if i not in busy]
                        if not avail:
                            return
                        matched = kwargs.get('index') if kwargs.get('index') in avail else avail[0]
                        print(f'⚠ {self.label}: 重连时硬件 ID {self.hwid!r} 未找到（可能换了 USB 口），'
                              f'自动接管剩余未占用设备序号 {matched}', flush=True)
                    elif matched != kwargs.get('index'):
                        print(f'{self.label}: 重连按硬件 ID {self.hwid!r} 更新设备序号 {kwargs.get("index")} → {matched}',
                              flush=True)
                    kwargs = dict(kwargs, index=matched)
                    self.index = matched
                    self._open_kwargs['index'] = matched
                    self._retry_kwargs['index'] = matched
            def _open_and_grab(kw: dict):
                c = open_camera(**kw)
                if not c.isOpened():
                    try:
                        c.release()
                    except Exception:
                        pass
                    return None, None
                ff = None
                for _ in range(8):
                    if self._closed:
                        break
                    ret, fr = c.read()
                    if ret and fr is not None:
                        ff = fr
                        break
                    time.sleep(0.08)
                if ff is None or self._closed:
                    try:
                        c.release()
                    except Exception:
                        pass
                    return None, None
                return c, ff

            cap, first_frame = _open_and_grab(kwargs)
            if first_frame is None and not self._closed and not self.hwid:
                # 未绑定 hwid 且原 index 打不开（例如 USB 瞬断重枚举后序号漂移）：自动尝试未被其它在线相机占用的空闲 MSMF 设备
                links = _enum_msmf_video_symlinks()
                if links:
                    busy = {p.index for p in self._peers if p is not self and not p.down}
                    for cand_idx in range(len(links)):
                        if cand_idx == kwargs.get('index') or cand_idx in busy or self._closed:
                            continue
                        alt_kw = dict(kwargs, index=cand_idx)
                        c_alt, ff_alt = _open_and_grab(alt_kw)
                        if ff_alt is not None:
                            print(f'⚠ {self.label}: 原序号 {kwargs.get("index")} 无响应，已自动接管重枚举后的空闲相机序号 {cand_idx}', flush=True)
                            cap, first_frame = c_alt, ff_alt
                            self.index = cand_idx
                            self._open_kwargs['index'] = cand_idx
                            self._retry_kwargs['index'] = cand_idx
                            break
            if first_frame is None and not self._closed:
                self._reconnect_attempts += 1
                # 第 3 次与第 12 次重连失败时，自动对该路摄像头所属单个 USB Hub 端口执行一次总线软插拔复位（上限 2 次防死循环）
                if self._reconnect_attempts in (3, 12) and sys.platform == 'win32':
                    only_one = (len(self._peers) <= 1)
                    cyc_ok, cyc_msg = _win_cycle_camera_usb_port(self.hwid, allow_single_fallback=only_one)
                    if cyc_ok:
                        print(f'🔄 {self.label}: 连续 {self._reconnect_attempts} 次重连无帧，已自动软复位所属 USB 端口 ({cyc_msg})，等待 3.5s 重试打开...', flush=True)
                        time.sleep(3.5)
                        if not self._closed:
                            cap, first_frame = _open_and_grab(kwargs)
                            if first_frame is None and not self._closed and not self._usb_cycled_warned:
                                self._usb_cycled_warned = True
                                print(f'⚠ {self.label}: USB 端口软复位 ({cyc_msg}) 后系统仍可识别相机但无视频流返回——相机内部固件死锁且 USB 口无断 5V 供电能力，需现场拔插该相机 USB 线 5 秒断电重启！', flush=True)
            if first_frame is None or self._closed:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:  # noqa: BLE001
                        pass
                return
            with self._reconnect_lock:
                if self._closed:
                    try:
                        cap.release()
                    except Exception:  # noqa: BLE001
                        pass
                else:
                    self._reconnect_result = (cap, first_frame)
        except Exception as e:  # noqa: BLE001 驱动层什么异常都可能抛，重连失败就下次再试
            if cap is not None:
                try:
                    cap.release()
                except Exception:  # noqa: BLE001
                    pass
            print(f'{self.label} 重连异常: {e}', flush=True)

    def _try_reconnect(self, now: float) -> bool:
        with self._reconnect_lock:
            res = self._reconnect_result
            self._reconnect_result = None
        if res is not None:
            cap, first_frame = res
            self.cap = cap
            self._after_open()
            if first_frame is not None:
                if self.need_resize:
                    first_frame = cv2.resize(first_frame, (self.actual_w, self.actual_h))
                if self._rot_code is not None:
                    first_frame = cv2.rotate(first_frame, self._rot_code)
                self.last_frame = first_frame
            print(f'{self.label} 已重新连上（断了 {_fmt_duration(self.down_seconds(now))}）', flush=True)
            self.down = False
            self.fail_streak = 0
            self._reconnect_attempts = 0
            self._usb_cycled_warned = False
            self.down_since = None
            self.retry_interval = self.RETRY_MIN_INTERVAL
            if self._reader_started:
                self.start_reader()
            return True

        if now - self.last_down_report >= self.DOWN_REPORT_INTERVAL:
            self.last_down_report = now
            reader = getattr(self, '_reader', None)
            stuck = reader is not None and not self._reader_dead.is_set()
            extra = '（等待旧驱动读取句柄退出）' if stuck else f'（间隔 {self.retry_interval:.0f}s）'
            print(f'!! {self.label} 已断联 {_fmt_duration(self.down_seconds(now))}，仍在尝试重连'
                  f'{extra}——如果是线松了需要人去插回去', flush=True)

        if self._reconnect_thread is not None and self._reconnect_thread.is_alive():
            return False
        if now < self.next_retry:
            return False
        # 旧 cap 必须已经完全退出（读取线程自己 release 完）才能开新的
        if getattr(self, '_reader', None) is not None and not self._reader_dead.is_set():
            self._reader_stop.set()
            return False
        self.next_retry = now + self.retry_interval
        self.retry_interval = min(self.retry_interval * 2, self.RETRY_MAX_INTERVAL)
        self._reconnect_thread = threading.Thread(
            target=self._reconnect_worker, args=(dict(self._retry_kwargs),), daemon=True
        )
        self._reconnect_thread.start()
        return False

    def _enter_down(self, now: float, reason: str):
        """判定这一路断联。若尚无读取线程则立即释放 cap；若有读取线程则通知其退出并自行释放。"""
        self.down = True
        self.down_since = now
        self.retry_interval = self.RETRY_MIN_INTERVAL
        self.next_retry = now + self.retry_interval
        self.last_down_report = now
        reader = getattr(self, '_reader', None)
        if reader is None:
            try:
                self.cap.release()
            except Exception:  # noqa: BLE001
                pass
        elif not self._reader_dead.is_set():
            self._reader_stop.set()
        print(f'{self.label} {reason}，其它摄像头/IMU 继续录，'
              f'这一路写占位帧并尝试重连（{self.RETRY_MIN_INTERVAL:.0f}s 起指数退避到 '
              f'{self.RETRY_MAX_INTERVAL:.0f}s）', flush=True)

    def read_resilient(self, now: float):
        """主循环用这个：永远返回一帧（真实帧或占位帧）+ 这帧是不是真的。
        掉线了就走重连逻辑，不抛异常、不让调用方停。"""
        reader = getattr(self, '_reader', None)
        # 读取线程自己退了（连续 DOWN_AFTER_SEC 秒抓不到帧）：这一路算断联
        if not self.down and reader is not None and self._reader_dead.is_set():
            self._enter_down(now, f'读取线程连续 {self.DOWN_AFTER_SEC:.0f}s 抓不到帧')

        if self.down:
            if self._try_reconnect(now):
                if self.last_frame is not None:
                    return self.last_frame, True
                ret, frame = self.read()
                if ret:
                    self.last_frame = frame
                    return frame, True
            self.dropped_ticks += 1
            return self._placeholder(now), False

        ret, frame = self.read()
        if ret:
            self.fail_streak = 0
            self.last_frame = frame
            return frame, True

        # 只有未起后台读取线程（同步预热阶段）才用 fail_streak 判掉线；
        # 后台读取线程已启动时，统一由 _reader_loop 连续 DOWN_AFTER_SEC 抓不到帧来判掉线，
        # 彻底杜绝"偶发丢 1 帧 → 主线程 3 tick 置 down 但不关 reader → 假死数小时"的自锁 Bug。
        if reader is None:
            self.fail_streak += 1
            if self.fail_streak >= self.FAIL_STREAK_TO_DOWN:
                self._enter_down(now, f'预热连续 {self.fail_streak} 次读取失败')
        self.dropped_ticks += 1
        if self.last_frame is not None:
            return self.last_frame, False
        return self._placeholder(now), False

    def fps_tick(self, now: float) -> float:
        cutoff = now - 1.0
        while self.ts_window and self.ts_window[0] < cutoff:
            self.ts_window.pop(0)
        self.ts_window.append(now)
        return float(len(self.ts_window))

    def close_writer(self):
        if self.video_writer:
            self.video_writer.close()
            self.video_writer = None

    def release(self):
        self._closed = True
        with self._reconnect_lock:
            res = self._reconnect_result
            self._reconnect_result = None
        if res is not None:
            try:
                res[0].release()
            except Exception:  # noqa: BLE001
                pass
        reader = getattr(self, '_reader', None)
        # 读取线程若还活着（stop_reader 已警告过），主线程就不要碰 cap：
        # Windows MSMF 上跨线程释放正在 grab 的句柄会段错误
        if reader is None or not reader.is_alive():
            try:
                self.cap.release()
            except Exception:  # noqa: BLE001 掉线时 cap 可能已经 release 过
                pass
        self.close_writer()


def draw_overlay(frame, cam_label, cam_fps, target_fps, imu_info, elapsed, frame_idx,
                  show_imu_values: bool = False, show_frame_info: bool = False,
                  down_cams: list[str] | None = None, alpha: float = 0.45):
    """
    画面左上角的叠加信息。

    分两档画，规则是「常态信息做水印，异常信息不打折」：

    - 常态（时间、机位、fps、每只狗的名字/编号/采样率）半透明，alpha 默认 0.45。
      这些字是录一整天都在的，画满不透明等于在每一帧上永久糊掉左上角，
      而那块位置照样是画面，狗真会走到那儿去。
    - 异常（某个设备 MISSING、某路摄像头掉线）不透明。它们是要人立刻去处理的，
      淡化了就等于藏起来。

    半透明只混合文字覆盖的那一小块，不动整帧。
    第一版是整帧 copy() + addWeighted，在 6 路 25fps 下就是每秒 150 次全帧
    （1280x720x3）的拷贝加混合，纯属白烧 CPU——文字实际只占左上角一小块。
    先用 getTextSize 量出真正要盖多大，只在那块 ROI 上混。
    """
    font, scale, thick = cv2.FONT_HERSHEY_SIMPLEX, 0.55, 1

    marks = []   # 常态：(文字, 行号, 列号, 颜色)，混合后变淡
    alarms = []  # 异常：同上，但不打折

    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:23]
    # #frame_idx（同步tick序号，核对丢帧用）/ t=elapsed（这一段已经录了多久）
    # 平时看画面用不上，默认不显示，排查对齐/丢帧问题时加 --show-frame-info 打开。
    if show_frame_info:
        marks.append((f'{ts}  [{cam_label}]  #{frame_idx}  t={elapsed:.1f}s  {cam_fps:.1f}/{target_fps}fps', 0, 0, (255, 255, 100)))
    else:
        marks.append((f'{ts}  [{cam_label}]  {cam_fps:.1f}/{target_fps}fps', 0, 0, (255, 255, 100)))

    # 一只狗一行，它的几个设备并排成列（ALL_DEVICES=1 时就是当班 + 备用两列）。
    #
    # 为什么不竖着排一列：全采是 8 个设备，竖排 8 行时"哪只狗的哪一个掉了"
    # 要来回数行才看得出来——而这恰恰是全采时最常看的一件事。并排之后同一行
    # 就是同一只狗，一眼扫过去哪行缺了一半就知道。
    #
    # 按 display_name（--dog-name）分组，跟开录前预检同一套分组规则。没给狗名时
    # display_name 就等于 label，每个设备自成一组 → 只有一列 → 跟原来一模一样。
    by_dog: dict = {}
    for item in imu_info:
        by_dog.setdefault(item[0].display_name, []).append(item)

    row = 1
    for items in by_dog.values():
        for col, (device, hz, lag_ms, missing, imu_row) in enumerate(items):
            # 名字后面跟上 imu 编号：文件名和 CSV 列名用的都是 imu1/imu2，画面上只有
            # 狗名的话，回头对着录像核"这条曲线是谁"还得再去翻当时的启动参数
            who = f'{device.display_name}/{device.label}' if device.display_name != device.label else device.label
            if missing or imu_row is None:
                alarms.append((f'[{who}] MISSING', row, col, (80, 80, 255)))
            else:
                # lag 的数值不再显示——它每帧都在跳，盯着也没有可操作性，真掉线了看
                # MISSING 就够。但还是拿它决定颜色：绿=跟得上，黄=有点滞后，红=明显
                # 滞后，扫一眼就知道健康不健康，不占任何字宽。
                color = (100, 255, 100) if lag_ms < 50 else (50, 200, 255) if lag_ms < 150 else (80, 80, 255)
                marks.append((f'[{who}] {hz:.1f}Hz', row, col, color))
            # 6轴实时数值：方便肉眼判断设备是不是静置在桌上没戴（加速度接近
            # (0,0,1g)、角速度接近0）还是真的戴在狗身上有动作。默认不显示（太占画面），
            # 需要看的时候加 --show-imu-values 打开。
            if show_imu_values and not missing and imu_row is not None:
                marks.append((f'  Acc  X={imu_row["acc_x"]:+.3f} Y={imu_row["acc_y"]:+.3f} '
                              f'Z={imu_row["acc_z"]:+.3f} g', row + 1, col, (200, 200, 200)))
                marks.append((f'  Gyro X={imu_row["gyro_x"]:+7.2f} Y={imu_row["gyro_y"]:+7.2f} '
                              f'Z={imu_row["gyro_z"]:+7.2f} °/s', row + 2, col, (200, 200, 200)))
        row += 3 if show_imu_values else 1

    def _w(text):
        return cv2.getTextSize(text, font, scale, 3)[0][0]

    # 列宽按设备那几行里最宽的一条算。两头都要排除：
    # 第一行的时间戳比设备行长得多，拿它当列距会把第二列推到画面外；
    # 摄像头掉线那条告警（下面才 append）同理，而且它是横跨整行的，不属于任何一列。
    # 所以这段必须卡在设备行画完、告警 append 之前。+24 是两列之间的间隙。
    _dev_texts = [t for t, r, _, _ in marks + alarms if r >= 1]
    col_stride = (max(_w(t) for t in _dev_texts) + 24) if _dev_texts else 0

    def pos(row, col=0):
        return (12 + col * col_stride, 28 + row * 26)

    def _put(canvas, text, row, col, color):
        p = pos(row, col)
        # 先画黑色粗一点当描边，再画正常颜色：不加描边的话，字压到浅色背景
        # （白墙、地板反光）上就完全看不见了，何况还要再淡一层
        cv2.putText(canvas, text, p, font, scale, (0, 0, 0), 3, cv2.LINE_AA)
        cv2.putText(canvas, text, p, font, scale, color, thick, cv2.LINE_AA)

    # 别的摄像头断了，在每一路画面上都挂一条红字——断掉那路的窗口是黑的没人看，
    # 得让盯着任何一个窗口的人都能看见"有一路掉了，去插线"
    if down_cams:
        alarms.append(('!! ' + '  '.join(down_cams) + '  <- check cable', row, 0, (60, 60, 255)))

    if marks:
        h, w = frame.shape[:2]
        # 量出常态文字真正占多大，只在这块上混合。+16 给描边和抗锯齿留边，
        # 少了会把最右边一列像素切掉，看着像字被啃了一口。
        # 告警是不打折画在原帧上的，但它也占位置——第二列如果全是 MISSING，
        # marks 里就没有那么宽的东西，ROI 会短一截，混合区跟实际字宽对不上。
        x1 = min(w, max(pos(0, c)[0] + _w(t) for t, _, c, _ in marks + alarms) + 16)
        y1 = min(h, pos(max(r for _, r, _, _ in marks + alarms))[1] + 12)
        roi = frame[0:y1, 0:x1]
        wm = roi.copy()
        for text, r, c, color in marks:
            _put(wm, text, r, c, color)
        cv2.addWeighted(wm, alpha, roi, 1.0 - alpha, 0, roi)

    for text, r, c, color in alarms:
        _put(frame, text, r, c, color)
    return frame


def _csv_has_data_rows(path: str) -> bool:
    """CSV 除了表头之外还有没有真实数据行。"""
    try:
        with open(path, 'r', encoding='utf-8-sig') as f:
            f.readline()  # 表头
            for line in f:
                if line.strip():
                    return True
    except OSError:
        return False
    return False


# 还在后台收尾的上一段（见 _run_one_segment 的 finally）。退出前要等它们写完
_finalize_threads: list = []


def _finalize_guarded(fn, base: str) -> None:
    """后台收尾出错不能让整个录制退出——打出来就行，这一段的配对文件可能不全，下一段照录。"""
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        print(f'!! 收尾 {os.path.basename(base)} 出错: {type(e).__name__}: {e}')


def wait_finalizers(timeout: float | None = None) -> None:
    """等后台收尾都做完（退出前调）。"""
    while _finalize_threads:
        t = _finalize_threads.pop(0)
        t.join(timeout)


def _seconds_to_next_hour(now: datetime) -> float:
    next_hour = (now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
    return (next_hour - now).total_seconds()


def parse_pairs(specs, cam_labels, device_labels):
    """
    把 --pair camN:imuM 解析成 {(cam标签, imu标签)} 的集合。
    返回 (集合, 错误信息列表)；集合为空 = 不限制、全排列。

    抽成纯函数是为了能测：它出过一次错——设备编号改成真号（imu9、imu11）之后，
    这里还在拿位置序号 imu1..imuN 去比对，于是完全正确的 --pair 全被判成
    "配对不存在"，直接退出、根本录不了。那种错语法检查和 NameError 检查都抓不到，
    只有真拿数据跑一遍才看得见。
    """
    pair_filter, errs = set(), []
    for spec in specs:
        if ':' not in spec:
            errs.append(f'--pair 格式应为 camN:imuM，收到: {spec!r}')
            continue
        c, i = spec.split(':', 1)
        pair_filter.add((c.strip().lower(), i.strip().lower()))
    if pair_filter and not errs:
        # 写错了要立刻报，别等录完一小时才发现一个配对文件都没生成
        # 用摄像头实际的 label，不是位置序号——加了 --camera-id 之后，
        # 一台机器只开 4 路也可以叫 cam4..cam7（狗场拆成两台电脑之后就是这样）。
        # 这里要是还按位置数，那 4 路会被当成 cam1..cam4，完全正确的
        # --pair cam4:imu10 会被判成"配对不存在"，直接退出、根本录不了——
        # 跟设备编号改成真号那次一模一样的错。
        cams = set(cam_labels)
        # 用设备实际的 label，不是位置序号——加了 --imu-label 之后设备就叫 imu9 了
        imus = set(device_labels)
        bad = [f'{c}:{i}' for c, i in sorted(pair_filter) if c not in cams or i not in imus]
        if bad:
            errs.append(f'--pair 里这些配对不存在: {", ".join(bad)}')
            errs.append(f'  可用摄像头: {", ".join(sorted(cams))}')
            errs.append(f'  可用设备:   {", ".join(sorted(imus))}')
    return pair_filter, errs


class PreviewSwitch:
    """
    预览窗口的开关，录制过程中可以随时切。

    为什么按键要从终端读，不用 cv2.waitKey：waitKey 只在有窗口且窗口有焦点时
    才收得到按键——窗口一旦全关掉，就再也按不开了，等于单向开关。
    从终端读 stdin 就没这个问题，窗口开着关着都能收。

    代价是要按回车（stdin 是行缓冲的）。想免回车就得用 msvcrt，但 Git Bash
    的 mintty 不是 Windows 控制台，msvcrt.kbhit 在那儿收不到东西，反而更糟。

    为什么值得做成可切换：6 路 720p 的 imshow 加 waitKey 实测吃掉每 tick
    30 多毫秒，开着大概掉四成帧率。但调试时又必须看——不看画面根本不知道
    cam1 对应的是哪个物理摄像头，也没法确认六只狗都在镜头里。
    """

    def __init__(self, on: bool):
        self.on = on
        self.stop_requested = False
        self._t = threading.Thread(target=self._reader, daemon=True)
        self._t.start()

    def _reader(self):
        # 没有 stdin 的时候（nohup / 后台跑）这个循环立刻结束，线程退出，
        # 开关就固定在启动值上——不会报错，也不会占着不放。
        for line in sys.stdin:
            cmd = line.strip().lower()
            if cmd in ('p', 'v'):
                self.on = not self.on
                print(f'[预览] {"打开" if self.on else "关掉"}'
                      + ('（帧率会降，看完再按 p + 回车关掉）' if self.on else '（帧率恢复）'))
            elif cmd == 'q':
                print('[预览] 收到 q，正在停止录制...')
                self.stop_requested = True
                return


def _link_or_copy(src: str, dst: str) -> None:
    """配对文件优先用硬链接，不行才真拷。

    一路摄像头配几只狗，就要生成几份同样的视频。原来是整份拷贝——公共那路
    （天花板上拍全场的）配 6 只狗，每小时就多出 6 份一模一样的整段视频，
    一天下来几十 G，纯属白烧。

    硬链接在同一块盘上是瞬间完成、不占额外空间的，而这些文件写完就不再改，
    共享同一份内容没有副作用。归档脚本 daily_archive.sh 早就是这么做的。
    跨盘或文件系统不支持时退回真拷贝。
    """
    try:
        if os.path.exists(dst):
            os.remove(dst)
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)


def _pairs_for(cameras, device, pair_filter):
    """这个设备要跟哪几路摄像头配对。pair_filter 为空 = 全排列（老行为）。

    狗场那种「一间一狗一摄像头」的场地必须限制：cam_i 和 imu_i 严格一一对应，
    全排列出来 36 份里 30 份是「A 房间的画面配 B 房间的狗」，纯废文件——而且每份
    都是一小时的 720p 视频拷贝，磁盘是成倍烧的。
    影棚那种一个大空间多只狗的场地相反：哪路摄像头拍到哪只狗事先不知道，
    全排列是有意义的，所以默认不限制。
    """
    if not pair_filter:
        return list(cameras)
    return [c for c in cameras if (c.label, device.label) in pair_filter]


def run_cameras(args, cameras: list[CameraStream], devices: list[ImuDevice], pair_filter=None):
    target_fps = args.cam_fps
    preview = PreviewSwitch(on=not args.no_preview)

    for cam in cameras:
        print(f'{cam.label} ({cam.index}): {cam.actual_w}x{cam.actual_h}  目标帧率: {target_fps}fps')

    print(f'[预览] 现在是{"开着的" if preview.on else "关着的"}。'
          '在这个终端敲 p + 回车 可以随时开关；敲 q + 回车 停止录制。'
          + ('（开着大概掉四成帧率，认完哪路摄像头是哪间就按 p 关掉）' if preview.on else ''))

    record_mode = (args.duration and args.duration > 0) or args.align_hourly
    loop_mode = args.loop and record_mode
    if args.loop and not record_mode:
        print('警告: --loop 需要配合 --duration 或 --align-hourly 使用，已忽略 --loop。')

    if record_mode and args.warmup_sec > 0:
        print(f'预热 {args.warmup_sec:.1f}s...')
        until = time.time() + args.warmup_sec
        while time.time() < until and not stop_event.is_set():
            for cam in cameras:
                cam.read_resilient(time.time())
            time.sleep(1.0 / target_fps)
        cam_report = '  '.join(
            f'{c.label}={_measure_actual_fps(c.cap, warmup=0, sample=10):.1f}fps' if not c.down else f'{c.label}=断联'
            for c in cameras)
        imu_report = '  '.join(f'{d.label}={d.current_hz():.1f}Hz' for d in devices)
        print(f'预热结束: {cam_report}  {imu_report}')

    # 预热用同步读（要现场测每路的真实 fps），预热完再切到后台读取线程。
    # 从这里开始主循环拿的是"每路最新的一帧"，不再挨个等。
    for cam in cameras:
        cam.start_reader()

    try:
        segment_no = 0
        while True:
            segment_no += 1
            if args.align_hourly:
                duration_seconds = _seconds_to_next_hour(datetime.now())
            else:
                duration_seconds = args.duration
            if loop_mode:
                if args.align_hourly:
                    end_at = (datetime.now() + timedelta(seconds=duration_seconds)).strftime('%H:%M:%S')
                    print(f'\n════ 第 {segment_no} 段录制开始（本段到 {end_at} 整点结束）════')
                else:
                    print(f'\n════ 第 {segment_no} 段录制开始 ════')
            should_stop = _run_one_segment(args, cameras, devices, target_fps, record_mode,
                                            duration_seconds, pair_filter, preview)
            if not loop_mode or should_stop or stop_event.is_set():
                break
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        for cam in cameras:
            cam.stop_reader()
            cam.release()
        try:
            cv2.destroyAllWindows()
        except cv2.error:
            pass
        if _finalize_threads:
            print('等上一段的收尾（配对文件）写完…')
            wait_finalizers()


def _run_one_segment(args, cameras: list[CameraStream], devices: list[ImuDevice],
                      target_fps: int, record_mode: bool, duration_seconds: float = 0,
                      pair_filter=None, preview=None) -> bool:
    """录制一段，返回是否应该整体停止（True=用户退出/出错，False=正常到时结束）。
    duration_seconds: 这一段实际要录多久——普通模式下就是 --duration；
    --align-hourly 模式下是"到下一个整点还剩多少秒"（每段都重新算一次，
    所以第一段可能不足一小时，后面每段都是整整一小时）。"""
    should_stop = [False]
    if preview is None:
        preview = PreviewSwitch(on=not args.no_preview)
    # 窗口是 imshow 顺手建的，关预览时得自己拆掉——否则六个窗口会僵在那儿，
    # 画面停在关掉的那一瞬间，看着像卡死了。只在"开→关"的那一 tick 拆一次。
    windows_up = preview.on

    # ── 监控墙 ──────────────────────────────────────────────────────────
    # 几路画面拼一张大图、一个窗口，点一下放大再点还原（见 preview_wall.py）。
    # 这些状态用单元素列表装着，是为了让鼠标回调能改到它们——回调是 cv2 在
    # 另一个上下文里调的，赋值给普通局部变量改不到外面。
    # 窗口标题只能是 ASCII：OpenCV 在 Windows 上按本地编码建窗口，中文标题
    # 出来是乱码（现场截图里就是 '鍵聂帘澶?IMU(multicam)'）
    WALL_WIN = 'IMU wall (multicam)'
    wall_on = bool(getattr(args, 'wall', False))
    wall_period = 1.0 / max(float(getattr(args, 'wall_fps', 8.0) or 8.0), 0.5)
    wall_last = [0.0]
    wall_zoom = [None]      # 放大的是第几路；None = 网格
    wall_state = [None]     # 当前画布的 shape；None = 窗口还没建
    # 各设备最近 10 秒每个 tick 缺没缺（1 = 缺），给墙上算「miss N%」。
    # 一个 tick 的"缺"= 那一帧前后 max_lag_ms（120ms）内没有 IMU 样本：狗场1 那个
    # 蓝牙适配器是一批一批往上送的（一次几百毫秒），数据其实一条不少，但夹在
    # 两批之间的 tick 就会闪一下 MISSING。所以光看瞬时会闪；比例才是"稳不稳"
    from collections import deque as _deque
    wall_miss = {d.label: _deque(maxlen=int(target_fps * 10)) for d in devices}

    def _on_wall_click(event, x, y, _flags, _param):
        # **回调里绝不能做重活也绝不能抛异常**：它跑在 cv2 的事件循环里，
        # 卡住或者抛出去都会连累录制那一 tick。这里只改一个整数。
        if event != cv2.EVENT_LBUTTONDOWN:
            return
        if wall_zoom[0] is not None:
            wall_zoom[0] = None          # 已经放大了 → 点哪儿都还原
            return
        shape = wall_state[0]
        if not shape:
            return
        n_live = len(cameras)
        cols, rows = preview_wall.grid_shape(n_live)
        if cols <= 0 or rows <= 0:
            return
        wall_zoom[0] = preview_wall.hit_test(x, y, n_live,
                                             shape[1] // cols, shape[0] // rows)

    frame_interval = 1.0 / target_fps
    save_overlay = not args.no_save_overlay
    # 事件驱动同步依赖IMU来新样本时唤醒 _new_sample_event；没有任何IMU设备时
    # （纯摄像头预览模式）这个事件永远不会被触发，每个tick都会傻等满
    # frame_interval*3 的超时才继续，把实际fps拖到远低于 --cam-fps 的水平
    # ——这种情况下没有IMU可同步，直接退化成固定定时器抓帧。
    imu_sync = not args.no_imu_sync and bool(devices)

    # 精确到毫秒，避免 --loop 循环录制时文件名撞车互相覆盖。
    now_dt = datetime.now()
    ts_tag = now_dt.strftime('%Y%m%d_%H%M%S%f')[:-3]
    # 按录制开始那天新建一个日期子文件夹（2026_7_18 这种格式，不补零），
    # 方便按天整理/归档，不用每天手动建目录或者在一堆文件里翻日期。
    day_dir = f'{now_dt.year}_{now_dt.month}_{now_dt.day}{args.day_suffix}'
    out_dir = os.path.join(args.out_dir, day_dir)
    # 调试模式（既没有 --duration 也没有 --align-hourly）什么都不写，就别建空目录了：
    # 每调一次留一个空的 2026_9_9_gouchang，归档扫目录时还得挨个判断
    if record_mode:
        os.makedirs(out_dir, exist_ok=True)
    base = os.path.join(out_dir, f'multicam_{ts_tag}')

    csv_file = meta_file = None
    csv_writer = meta_writer = None

    csv_header = ['timestamp']
    meta_header = ['frame_idx', 'timestamp']
    for cam in cameras:
        meta_header.append(f'{cam.label}_fps')
    for cam in cameras:
        meta_header.append(f'{cam.label}_missing')  # 1 = 这一 tick 这路摄像头没拿到真实帧（占位帧）
    for d in devices:
        csv_header += [f'{d.label}_acc_x', f'{d.label}_acc_y', f'{d.label}_acc_z',
                        f'{d.label}_gyro_x', f'{d.label}_gyro_y', f'{d.label}_gyro_z']
        meta_header += [f'{d.label}_imu_timestamp', f'{d.label}_lag_ms', f'{d.label}_missing',
                         f'{d.label}_hz', f'{d.label}_acc_x', f'{d.label}_acc_y', f'{d.label}_acc_z',
                         f'{d.label}_gyro_x', f'{d.label}_gyro_y', f'{d.label}_gyro_z']

    if record_mode:
        use_ffmpeg = shutil.which('ffmpeg') is not None
        for cam in cameras:
            video_path = f'{base}_{cam.label}_raw.mp4'
            if use_ffmpeg:
                cam.video_writer = _FfmpegVfrSink(video_path, cam.actual_w, cam.actual_h, crf=args.video_crf)
            else:
                fourcc = cv2.VideoWriter_fourcc(*'mp4v')
                cam.video_writer = _Cv2CfrSink(video_path, fourcc, float(target_fps), cam.actual_w, cam.actual_h)
                print(f'警告: 未找到 ffmpeg，{cam.label} 退化为固定 fps 写入视频。')
            print(f'  {cam.label} 视频→{video_path}')

        csv_file = open(f'{base}.csv', 'w', newline='', encoding='utf-8-sig')
        csv_writer = csv.writer(csv_file)
        csv_writer.writerow(csv_header)
        meta_file = open(f'{base}_meta.csv', 'w', newline='', encoding='utf-8-sig')
        meta_writer = csv.writer(meta_file)
        meta_writer.writerow(meta_header)

        for d in devices:
            raw_file = open(f'{base}_{d.label}_raw.csv', 'w', newline='', encoding='utf-8-sig')
            raw_writer = csv.writer(raw_file)
            raw_writer.writerow(RAW_CSV_HEADER)
            d.set_raw_writer(raw_writer)
            d._raw_file = raw_file

        print(f'录制模式: {duration_seconds:.0f}s  组合CSV→{base}.csv  对齐信息→{base}_meta.csv')
        for d in devices:
            print(f'  {d.label} 原始流水→{base}_{d.label}_raw.csv')
    else:
        print('实时模式（按 Q 或 Ctrl+C 退出）。')

    start_time = time.time()
    next_tick = start_time
    frame_idx = 0
    elapsed = 0.0
    first_tick_ts_ms = None
    last_tick_ts_ms = None
    max_lag_ms = 3 * (1000.0 / target_fps)

    # --profile：把每个环节的耗时测出来。之前靠猜——先怀疑采集分辨率，改成 720p
    # 直采之后帧率只从 5 涨到 8，等于猜错了。与其继续猜不如测。
    prof = {k: 0.0 for k in ('读摄像头', '取IMU+写CSV', '画叠加信息', '写给ffmpeg', '显示窗口', 'waitKey')} \
        if getattr(args, 'profile', False) else None
    if prof:
        prof['_n'] = 0
        prof['_last'] = time.perf_counter()

    # --status-sec：每隔一段时间打一行"现在什么情况"。
    #
    # 跟 --profile 的分工：profile 是出问题时拿来定位瓶颈的（每 5 秒、六个耗时
    # 数字，刷屏），这个是无人值守跑一整夜时留在日志里的——第二天回看日志就知道
    # 哪个时段掉帧、哪个 IMU 断过，不用去翻视频画面。默认开着。
    #
    # 摄像头那一栏逐路报 fps。
    #
    # 第一版这里只报"占位帧比例"，理由写的是"七路共用同一个 tick，fps 必然一样"
    # ——那是错的：fps_tick 只在这一路交出真实帧时才计数（见 cam_fps_list 那行），
    # 所以某一路掉帧时它的 fps 就是比别人低，这正是最该一眼看到的东西。
    # 占位比例留着当注脚：光看 fps 分不出"整体 tick 慢"还是"就这一路在掉"。
    status_sec = getattr(args, 'status_sec', 60.0)
    st = None
    if status_sec > 0:
        st = {'last': time.perf_counter(), 'ticks': 0,
              'cam_miss': [0] * len(cameras),
              'imu_miss': {d.label: 0 for d in devices}}

    try:
        while not stop_event.is_set():
            if imu_sync:
                # 事件驱动：等任意一个设备来了新样本再抓帧，但等待时间不超过
                # 到下一个预定tick还剩多少（而不是固定的frame_interval*3）——
                # 否则IMU一直没有新样本送达时（比如断联、还没连上），每次都会
                # 傻等满这个固定超时，把实际fps拖到远低于目标fps，即使非
                # --imu-sync模式本可以跑到目标fps。
                remaining = next_tick - time.time()
                if remaining > 0:
                    _new_sample_event.wait(timeout=remaining)
                    # 被新样本提前叫醒之后，还是要等到预定 tick 才抓帧。
                    #
                    # 少了这一句，tick 就由 IMU 的到包速率驱动：8 个设备 50Hz 就是
                    # 每秒 400 个事件，wait() 每次立刻返回，实际帧率变成"循环体
                    # 能跑多快"，跟 --cam-fps 再没关系。2026-09-11 影棚实测 52fps，
                    # 目标是 25——视频大一倍，而且多烧的那份编码 CPU 正好是在跟
                    # BLE 回调线程抢（#202 在狗场量过：CPU 让出来，IMU 缺帧从
                    # 17% 掉到 0~2%）。
                    #
                    # 8cc9b51 修"IMU 一直不送样本时 fps 被拖到远低于目标"的时候
                    # 把这一句删掉了。那个场景由上面的 timeout=remaining 保住
                    # （没有事件就正好超时在 next_tick 上），跟这一句不冲突：
                    # 没样本 → 超时唤醒，已经到点，这里不睡；有样本 → 提前唤醒，
                    # 这里补到点。两种都是目标帧率。
                    now = time.time()
                    if now < next_tick:
                        time.sleep(next_tick - now)
                _new_sample_event.clear()
                next_tick += frame_interval
                # 循环体比 frame_interval 还慢时（狗场七路 720p 就是这样，一个
                # tick 45ms），next_tick 会一直落在过去、而且越积越多。等负载降
                # 下来会连着猛抓一串帧追进度，追的这些帧时间戳挤在一起、对标注
                # 没用。落后就重新对齐，欠下的不补。
                if next_tick < time.time():
                    next_tick = time.time() + frame_interval
            else:
                now = time.time()
                sleep_s = next_tick - now
                if sleep_s > 0:
                    time.sleep(sleep_s)
                next_tick += frame_interval

            tick_ts = time.time()
            tick_mono = time.perf_counter()   # 墙的刷新节奏用单调钟，不受系统改时间影响
            tick_ts_ms = tick_ts * 1000.0
            frame_idx += 1
            elapsed = tick_ts - start_time
            if tick_ts < start_time:
                continue

            if first_tick_ts_ms is None:
                first_tick_ts_ms = tick_ts_ms
            last_tick_ts_ms = tick_ts_ms

            # 某路摄像头读失败不再整体退出：掉线的那一路写占位帧、后台重连，
            # 其它摄像头和 IMU 照常录（见 CameraStream.read_resilient）
            frames = []
            cam_missing = []
            read_failed = False
            _t = time.perf_counter() if prof else 0.0
            for cam in cameras:
                frame, ok = cam.read_resilient(tick_ts)
                frames.append(frame)
                cam_missing.append(0 if ok else 1)
            if prof:
                prof['读摄像头'] += time.perf_counter() - _t
                _t = time.perf_counter()

            tick_ts_str = datetime.fromtimestamp(tick_ts).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
            cam_fps_list = [cam.fps_tick(tick_ts) if ok == 0 else 0.0 for cam, ok in zip(cameras, cam_missing)]

            csv_row = [tick_ts_str]
            meta_row = [frame_idx, tick_ts_str] + [f'{fps:.1f}' for fps in cam_fps_list] + cam_missing
            imu_info = []

            for d in devices:
                imu_row, lag_ms, missing = d.find_nearest(tick_ts_ms, max_lag_ms)
                if wall_on:
                    wall_miss[d.label].append(1 if (missing or imu_row is None) else 0)
                hz = d.current_hz()
                if missing or imu_row is None:
                    acc = ['', '', '']
                    gyro = ['', '', '']
                    imu_ts_str = ''
                    lag_str = f'{lag_ms:.1f}' if lag_ms != float('inf') else ''
                    missing_flag = 1
                else:
                    acc = [f"{imu_row['acc_x']:.6f}", f"{imu_row['acc_y']:.6f}", f"{imu_row['acc_z']:.6f}"]
                    gyro = [f"{imu_row['gyro_x']:.6f}", f"{imu_row['gyro_y']:.6f}", f"{imu_row['gyro_z']:.6f}"]
                    imu_ts_str = datetime.fromtimestamp(imu_row['pc_ms'] / 1000.0).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
                    lag_str = f'{lag_ms:.1f}'
                    missing_flag = 0
                csv_row += acc + gyro
                meta_row += [imu_ts_str, lag_str, missing_flag, f'{hz:.1f}', *acc, *gyro]
                imu_info.append((d, hz, lag_ms, missing, imu_row))

            if csv_writer:
                csv_writer.writerow(csv_row)
            if meta_writer:
                meta_writer.writerow(meta_row)
            if prof:
                prof['取IMU+写CSV'] += time.perf_counter() - _t

            down_cams = [f'{c.label} DOWN {_fmt_duration(c.down_seconds(tick_ts))}' for c in cameras if c.down]
            for cam, frame, cam_fps in zip(cameras, frames, cam_fps_list):
                # 这一路只显示跟它配对的那几只狗。狗场是一间一狗一摄像头，
                # 六只全列在每个画面上纯是噪声——盯 cam1 的人只关心 cam1 那间的狗。
                # 影棚没设 pair_filter，全显示（那边一个大空间，哪路都可能拍到哪只）。
                cam_imu_info = ([x for x in imu_info if (cam.label, x[0].label) in pair_filter]
                                if pair_filter else imu_info)
                if prof: _t = time.perf_counter()
                if not save_overlay and (not preview.on or wall_on):
                    # 既不写进视频、也没有窗口看——画了直接扔。
                    # 实测 draw_overlay 只有 0.31ms/路（六路 1.9ms），省不了多少，
                    # 但纯浪费的活没有留着的理由。
                    display = frame
                else:
                    # save_overlay 时原始帧后面用不到了（写进视频的就是带叠加的
                    # 这张），直接就地画，省掉每路每 tick 一次 2.76MB 的整帧拷贝。
                    # 不 save_overlay 但要预览时，才需要留一张干净的原图写视频。
                    canvas = frame if save_overlay else frame.copy()
                    display = draw_overlay(canvas, cam.label, cam_fps, target_fps, cam_imu_info, elapsed, frame_idx,
                                            show_imu_values=args.show_imu_values,
                                            show_frame_info=args.show_frame_info,
                                            down_cams=down_cams if not cam.down else None,
                                            alpha=args.overlay_alpha)
                if prof:
                    prof['画叠加信息'] += time.perf_counter() - _t
                    _t = time.perf_counter()
                if cam.video_writer:
                    cam.video_writer.write(display if save_overlay else frame)
                if prof:
                    prof['写给ffmpeg'] += time.perf_counter() - _t
                    _t = time.perf_counter()
                if preview.on and not wall_on:
                    try:
                        cv2.imshow(f'IMU(multicam) {cam.label}', display)
                    except cv2.error:
                        if not record_mode:
                            print('cv2.imshow 不支持（可能是 headless 版本）。')
                            read_failed = True
                            should_stop[0] = True
                if prof:
                    prof['显示窗口'] += time.perf_counter() - _t

            if wall_on and preview.on and (tick_mono - wall_last[0]) >= wall_period:
                wall_last[0] = tick_mono
                labels = []
                for cam, cam_fps in zip(cameras, cam_fps_list):
                    if save_overlay:
                        # 这一路的画面里已经画着时间/机位/帧率/Hz 了（那份是要写进
                        # 视频的），墙再写一遍就是同样的数字并排出现两次
                        labels.append('')
                        continue
                    segs = [(cam.label, 'bad' if cam.down else 'ok'),
                            ('DOWN' if cam.down else f'{cam_fps:.0f}fps', 'bad' if cam.down else 'ok')]
                    for d, hz, _lag, missing, _row in (
                            [x for x in imu_info if (cam.label, x[0].label) in pair_filter]
                            if pair_filter else imu_info):
                        # 一只狗两个项圈轮换时名字一样，带上编号才分得清是哪个（dongde#9 / dongde#10）
                        name = d.display_name or d.label
                        if d.display_name and d.display_name != d.label:
                            name = f'{d.display_name}#{d.label.removeprefix("imu")}'
                        # 「当下断了」红字 MISSING，一眼看得到；最近 10 秒里断过的比例
                        # 跟在后面——只看瞬时会闪，只看比例又看不出此刻是不是断着
                        recent = wall_miss.get(d.label)
                        pct = (100.0 * sum(recent) / len(recent)) if recent else 0.0
                        if missing:
                            segs.append((f'{name} MISSING {pct:.0f}%', 'bad'))
                        elif pct >= 1.0:
                            segs.append((f'{name} {hz:.0f}Hz miss{pct:.0f}%', 'warn'))
                        else:
                            segs.append((f'{name} {hz:.0f}Hz', 'ok'))
                    labels.append(segs)
                try:
                    canvas = preview_wall.compose(
                        frames, labels, tile_w=args.wall_width or None,
                        down=[c.down for c in cameras], zoom=wall_zoom[0])
                    if wall_state[0] is None:
                        # AUTOSIZE：窗口跟画布一样大。第一版用 WINDOW_NORMAL，Windows 上
                        # 它的初始尺寸跟图片没关系，开出来是左上角一个火柴盒，
                        # 要人自己拖大。画布本来就按屏幕算好了，不需要可缩放
                        cv2.namedWindow(WALL_WIN, cv2.WINDOW_AUTOSIZE)
                        cv2.moveWindow(WALL_WIN, 0, 0)
                        cv2.setMouseCallback(WALL_WIN, _on_wall_click)
                    wall_state[0] = canvas.shape
                    cv2.imshow(WALL_WIN, canvas)
                except cv2.error:
                    if not record_mode:
                        print('cv2.imshow 不支持（可能是 headless 版本）。')
                        read_failed = True
                        should_stop[0] = True

            if read_failed:
                break

            if record_mode and elapsed >= duration_seconds:
                print(f'\n已达到录制时长 {duration_seconds:.0f}s，停止。')
                break

            if preview.stop_requested:
                print('\n收到 q，停止录制。')
                should_stop[0] = True
                break

            if windows_up and not preview.on:
                wall_state[0] = None
                wall_zoom[0] = None
                try:
                    cv2.destroyAllWindows()
                    cv2.waitKey(1)  # 不再泵一次事件循环，窗口只是"被要求关闭"，不会真消失
                except cv2.error:
                    pass
                windows_up = False
            elif preview.on:
                windows_up = True

            if prof: _t = time.perf_counter()
            # 没有窗口就不用 waitKey（它只为窗口事件循环服务），那一下也不便宜
            if not preview.on:
                key = 0xFF
            else:
                try:
                    key = cv2.waitKey(1) & 0xFF
                except cv2.error:
                    key = 0xFF
            if st is not None:
                st['ticks'] += 1
                for _i, _m in enumerate(cam_missing):
                    if _m:
                        st['cam_miss'][_i] += 1
                for _d, _hz, _lag, _ms, _row in imu_info:
                    if _ms or _row is None:
                        st['imu_miss'][_d.label] += 1
                _now = time.perf_counter()
                if _now - st['last'] >= status_sec:
                    _span = _now - st['last']
                    _n = max(st['ticks'], 1)
                    _cam_parts = []
                    for _i, _c in enumerate(cameras):
                        _miss = st['cam_miss'][_i]
                        _txt = f'{_c.label} {(_n - _miss) / _span:.1f}'
                        if _miss:
                            _txt += f'(占位{_miss * 100.0 / _n:.0f}%)'
                        _cam_parts.append(_txt)
                    _cam_txt = '  '.join(_cam_parts)
                    # Hz 取当下瞬时值（各设备自己的一秒滑窗），断过的额外标出来：
                    # 只看瞬时 Hz 的话，中间断了 30 秒又连回来是看不出来的
                    _imu_parts = []
                    for _d in devices:
                        _m = st['imu_miss'][_d.label]
                        _tag = f'{_d.label} {_d.current_hz():.0f}'
                        if _m:
                            _tag += f'(缺{_m * 100.0 / _n:.0f}%)'
                        _imu_parts.append(_tag)
                    print(f'[状态] 已录 {elapsed:.0f}s  tick {st["ticks"] / _span:.1f}/{target_fps}fps\n'
                          f'       摄像头 {_cam_txt}  fps\n'
                          f'       IMU    {"  ".join(_imu_parts)}  Hz', flush=True)
                    st['last'] = _now
                    st['ticks'] = 0
                    st['cam_miss'] = [0] * len(cameras)
                    st['imu_miss'] = {d.label: 0 for d in devices}
            if prof:
                prof['waitKey'] += time.perf_counter() - _t
                prof['_n'] += 1
                if time.perf_counter() - prof['_last'] >= 5.0:
                    n = max(prof['_n'], 1)
                    span = time.perf_counter() - prof['_last']
                    parts = ' '.join(f'{k}={prof[k] / n * 1000:.1f}ms'
                                     for k in ('读摄像头', '取IMU+写CSV', '画叠加信息', '写给ffmpeg', '显示窗口', 'waitKey'))
                    print(f'[profile] {n / span:.1f} tick/s  每 tick: {parts}')
                    for k in list(prof):
                        if not k.startswith('_'):
                            prof[k] = 0.0
                    prof['_n'] = 0
                    prof['_last'] = time.perf_counter()
            if key in (ord('q'), ord('Q'), 27):
                should_stop[0] = True
                break

    except KeyboardInterrupt:
        should_stop[0] = True
    finally:
        if stop_event.is_set():
            should_stop[0] = True
        # 收尾（等六七路 ffmpeg 把缓冲刷完、逐路核对帧数、生成配对 CSV 和硬链接）要十几秒。
        # 以前是同步做完才开下一段：整点之后那十几秒没人录，一天 24 段就丢十几分钟——
        # 平台上"录了多久"一天最多 23 小时 45 分就是这么来的。
        # 现在把这一段用到的句柄全摘下来交给后台线程收尾，主循环立刻开下一段。
        # 摄像头读取线程一直在跑，不受影响；IMU 的 raw_writer 先摘掉（BLE 线程还在往里写），
        # 下一段马上会挂新的。
        writers = [(cam.label, cam.video_writer) for cam in cameras]
        for cam in cameras:
            cam.video_writer = None
        cam_report = [(cam.label, cam.dropped_ticks, cam.down) for cam in cameras]
        for cam in cameras:
            cam.dropped_ticks = 0
        raw_files = []
        for d in devices:
            d.set_raw_writer(None)
            if hasattr(d, '_raw_file'):
                raw_files.append(d._raw_file)
                del d._raw_file
        _tick_n, _elapsed, _t0, _t1 = frame_idx, elapsed, first_tick_ts_ms, last_tick_ts_ms
        _csv_file, _meta_file = csv_file, meta_file

        def _finalize():
            frame_idx, elapsed, first_tick_ts_ms, last_tick_ts_ms = _tick_n, _elapsed, _t0, _t1
            for _label, w in writers:
                if w:
                    w.close()
            if _csv_file:
                _csv_file.close()
            if _meta_file:
                _meta_file.close()
            for f in raw_files:
                f.close()
            print(f'\n共采集 {frame_idx} 个同步tick  {elapsed:.1f}s')
            for label, dropped, is_down in cam_report:
                if dropped:
                    state = '仍未连上' if is_down else '已恢复'
                    print(f'  [{label}] 本段有 {dropped} 个 tick 没拿到真实帧（占位帧顶替，{state}）')
            # 设备从头到尾一条数据都没来（没连上/一开始就断了），它的 raw.csv 就只有
            # 一行表头。这种设备下面不要再生成配对文件——配对文件是最终要传上 NAS、
            # 进标注平台的东西，一个只有表头的 CSV 到了那边就是个打开就报错、算不出
            # 任何指标的空样本，还得有人回过头来一个个删。宁可这一路没有文件，
            # 也不要一个看起来正常、其实是空的文件。
            dead_devices = set()
            if record_mode:
                for d in devices:
                    if not _csv_has_data_rows(f'{base}_{d.label}_raw.csv'):
                        dead_devices.add(d.label)
                if dead_devices:
                    print()
                    print(f'!! 警告: {"、".join(sorted(dead_devices))} 整段没有收到任何数据'
                          f'（raw.csv 只有表头）——不会为它生成配对文件。')
                    print('!! 检查一下设备有没有连上、是不是没电了，这一段这几路的数据是丢了的。')

            if record_mode:
                print(f'已保存: {base}.csv  {base}_meta.csv')
                for cam in cameras:
                    print(f'       {base}_{cam.label}_raw.mp4')
                for d in devices:
                    print(f'       {base}_{d.label}_raw.csv')
                print()
                print('── 自动对齐校验（各摄像头帧数 vs 组合CSV行数）──')
                # 每个 tick 都同时读了所有摄像头一帧，所以每路摄像头的视频帧数理论上
                # 应该都严格等于 frame_idx（组合 CSV 的行数）；check_alignment.py 假设
                # 视频和 CSV 同名成对，这里视频是 {base}_{label}.mp4、CSV 是共享的
                # {base}.csv，不满足它的命名假设，所以直接读帧数自己比对，不复用它。
                for cam in cameras:
                    video_path = f'{base}_{cam.label}_raw.mp4'
                    cap_check = cv2.VideoCapture(video_path)
                    actual_frames = int(cap_check.get(cv2.CAP_PROP_FRAME_COUNT))
                    cap_check.release()
                    if actual_frames == frame_idx:
                        print(f'  [{cam.label}] ✔ 帧数与组合CSV行数一致: {actual_frames}')
                    else:
                        print(f'  [{cam.label}] ✘ 帧数不一致: 视频 {actual_frames} 帧, CSV {frame_idx} 行')

                print()
                resampled_pairs = []  # (cam_label, device_label, resampled_base)
                if args.no_resample:
                    # 不降采样，但原始数据也按 cam x imu 两两配对复制一份（内容还是
                    # 原始频率，不经过 resample_raw_imu），方便直接拖拽上传标注；
                    # 配对之外，单独的 {base}_camN_raw.mp4/{base}_imuM_raw.csv 原始
                    # 文件也保留，两种都留，不删。
                    #
                    # CSV这一份用 write_anchored_raw_csv() 而不是直接复制：对齐到
                    # first_tick_ts_ms/last_tick_ts_ms（视频第一帧/最后一帧的真实
                    # 时间戳），不改动/不插值任何真实数值。除了开头（IMU连接延迟
                    # 导致第一条真实数据比视频晚几百毫秒到1秒）、结尾（裁掉视频
                    # 结束之后的部分）这两处边界，中间只要检测到相邻两条真实样本
                    # 间隔超过1秒（信号断联，比如设备被压住），也会在缺口两头各
                    # 插一行数据。这些"没有真实信号"的行统一用6轴全0填充（而不是
                    # 留空）：6轴同时全为0在真实IMU数据里不可能出现（重力会让加速
                    # 度至少有读数），既能让Label Studio图表上显示为一段贴着0的
                    # 平线、不会被误当成真实变化去标注，也方便下游训练代码用一条
                    # "全0→判定缺失，跳过"的简单规则识别，无需处理空值/NaN。
                    print('── --no-resample：不降采样，原始数据按 cam x imu 配对（原始文件也保留，时间轴已对齐视频起止）──')
                    for d in devices:
                        if d.label in dead_devices:
                            print(f'  跳过 {d.label}：整段没有数据，不生成配对文件')
                            continue
                        want = _pairs_for(cameras, d, pair_filter)
                        if not want:
                            continue
                        # 同一个设备配几路摄像头，裁出来的 CSV 内容是**完全一样**的
                        # （同一份原始流水、同一个裁剪窗口），只是文件名不同。
                        # 所以只裁一次，其余硬链接过去——加了公共那路之后每个设备要配
                        # 两路，原来是实打实写两遍：一小时 50Hz 的流水十几 MB，六只狗
                        # 一天下来白写好几 G。
                        # 降采样那条路本来就是这么做的（第一路算、其余复制），
                        # 只有这条 raw 路一直没跟上。
                        first_base = f'{base}_{want[0].label}_{d.label}_raw'
                        try:
                            write_anchored_raw_csv(
                                f'{base}_{d.label}_raw.csv', f'{first_base}.csv',
                                t_start_ms=first_tick_ts_ms, t_end_ms=last_tick_ts_ms,
                            )
                        except OSError as e:
                            print(f'生成 {first_base}.csv 失败: {e}')
                            continue
                        for cam in want:
                            pair_base = f'{base}_{cam.label}_{d.label}_raw'
                            try:
                                _link_or_copy(f'{base}_{cam.label}_raw.mp4', f'{pair_base}.mp4')
                                if pair_base != first_base:
                                    _link_or_copy(f'{first_base}.csv', f'{pair_base}.csv')
                                print(f'  {pair_base}.mp4 / .csv（{cam.label} 原始视频 + {d.label} 原始数据，'
                                      f'文件名一致可直接拖拽配对）')
                            except OSError as e:
                                print(f'生成 {pair_base} 配对文件失败: {e}')
                else:
                    print('── 降采样（每路摄像头 x 每个设备各生成一对同名 mp4/csv）──')
                    for d in devices:
                        if not cameras:
                            continue
                        if d.label in dead_devices:
                            print(f'  跳过 {d.label}：整段没有数据，不生成配对文件')
                            continue
                        # 每个设备只需要算一次降采样，但要让每一对 mp4/csv 文件名（去掉
                        # 扩展名）完全一致才能直接拖进 Label Studio 配对，所以第一路摄像头
                        # 直接把降采样结果写到配对文件名下，其余摄像头再从这份结果复制过去
                        # （内容完全相同，只是复制成不同文件名，方便按文件名对拖拽上传）。
                        want = _pairs_for(cameras, d, pair_filter)
                        if not want:
                            continue
                        first_pair_base = f'{base}_{want[0].label}_{d.label}_resampled{args.resample_hz:g}hz'
                        resample_raw_imu(
                            f'{base}_{d.label}_raw.csv', f'{first_pair_base}.csv', args.resample_hz,
                            t_start_ms=first_tick_ts_ms, t_end_ms=last_tick_ts_ms,
                        )
                        for cam in want:
                            pair_base = f'{base}_{cam.label}_{d.label}_resampled{args.resample_hz:g}hz'
                            try:
                                _link_or_copy(f'{base}_{cam.label}_raw.mp4', f'{pair_base}.mp4')
                                if cam is not want[0]:
                                    _link_or_copy(f'{first_pair_base}.csv', f'{pair_base}.csv')
                                print(f'  {pair_base}.mp4 / .csv（{cam.label} 视频 + {d.label} 降采样数据，'
                                      f'文件名一致可直接拖拽配对）')
                                resampled_pairs.append((cam.label, d.label, pair_base))
                            except OSError as e:
                                print(f'生成 {pair_base} 配对文件失败: {e}')

                if args.resample_only and not devices:
                    # 没有配置任何IMU设备（纯视频录制模式）时不会生成任何
                    # resampled配对文件——这里如果照常删除原始 {base}_camX.mp4/
                    # .csv，就是把唯一的视频/数据删掉、什么都不剩，所以这种情况
                    # 下 --resample-only 直接忽略，原始文件原样保留。
                    print(f'\n--resample-only: 没有配置IMU设备，没有resampled文件可替代，'
                          f'已忽略 --resample-only，原始文件保留。')
                elif args.resample_only:
                    for cam in cameras:
                        try:
                            os.remove(f'{base}_{cam.label}_raw.mp4')
                        except OSError as e:
                            print(f'删除 {base}_{cam.label}_raw.mp4 失败: {e}')
                    for p in (f'{base}.csv', f'{base}_meta.csv'):
                        try:
                            os.remove(p)
                        except OSError as e:
                            print(f'删除 {p} 失败: {e}')
                    for d in devices:
                        try:
                            os.remove(f'{base}_{d.label}_raw.csv')
                        except OSError as e:
                            print(f'删除 {base}_{d.label}_raw.csv 失败: {e}')
                    print(f'\n--resample-only: 已删除原始文件，只保留各摄像头x设备的 resampled mp4/csv')

        # 循环录制且还要继续：后台收尾，主循环马上开下一段。最后一段 / 出错退出：就地收尾，
        # 免得进程退了文件还没写完
        if record_mode and args.loop and not should_stop[0]:
            t = threading.Thread(target=_finalize_guarded, args=(_finalize, base), name=f'finalize-{ts_tag}')
            t.start()
            _finalize_threads.append(t)
        else:
            _finalize_guarded(_finalize, base)

    return should_stop[0]


def run_probe(args, cam_indices: list[int], devices: list[ImuDevice], probe_seconds: float = 5.0,
              cam_labels: list[str] | None = None):
    """探测每路摄像头能力 + 短暂连接所有 IMU 设备测量各自实际输出频率，不录制。"""
    # 探测打印的机位号要跟真正录的时候一致，否则拿 --probe 去核对"哪一路是哪个
    # 房间"会得到一份跟实际录出来对不上的对照表
    labels = cam_labels or [f'cam{i}' for i in range(1, len(cam_indices) + 1)]
    for cam_label, cam_idx in zip(labels, cam_indices):
        print(f'── {cam_label} (摄像头 {cam_idx}) ──')
        probe_camera(cam_idx, backend=args.backend, fourcc=args.fourcc)

    print(f'── IMU 设备能力探测（连接 {probe_seconds:.0f} 秒测量各设备实际频率）──')
    t = threading.Thread(target=ble_thread_main, args=(devices, args.scan_timeout), daemon=True)
    t.start()
    time.sleep(2.0 + probe_seconds)
    stop_event.set()
    t.join(timeout=3.0)

    for d in devices:
        print(f'  [{d.label}] ({d.dev_type}={d.ident})  实际输出频率: 约 {d.current_hz():.1f} Hz')
    print('  （这是设备当前配置的频率，不是"最大支持频率"；WitMotion 具体可选档位需要在'
          '官方上位机软件里查看/修改。）')


def main():
    ap = argparse.ArgumentParser(description='多个摄像头 + 多个 IMU 设备同步采集')
    ap.add_argument('--camera', action='append', type=int, required=True,
                    help='摄像头编号，可重复传多个，例如 --camera 0 --camera 1')
    ap.add_argument('--camera-id', action='append', type=int, default=[], metavar='N',
                    help='这一路的真实机位号（文件名里的 camN）。顺序跟 --camera 对齐，'
                         '要么全给要么都不给；不给就按位置排 cam1..camN（老行为）。\n'
                         '一个场地拆到多台电脑上录的时候必须用它：第二台只开 4 路，'
                         '但那 4 路是 4/5/6 号单间和 7 号公共区，按位置排会叫 cam1..cam4，'
                         '跟第一台的 cam1 撞车——文件传到同一个 NAS 目录就再也分不出来了。')
    ap.add_argument('--imu', action='append', default=[],
                    help='IMU 设备，格式 类型=标识，可重复传多个。见 imu_camera_sync_multi.py 说明。'
                         '不传就是纯摄像头预览模式，不连IMU（组合CSV里就不会有对应的acc/gyro列）。')
    ap.add_argument('--dog-name', action='append', default=[],
                    help='画面叠加信息里显示的名字，按 --imu 出现的顺序一一对应（第几个 --dog-name '
                         '对应第几个 --imu），比如 --imu wit=WT1 --imu wit=WT4 --dog-name bibi '
                         '--dog-name titi 就是 WT1 显示成 bibi、WT4 显示成 titi。只影响画面上的'
                         '显示名字，不影响文件名/CSV列名（那些还是用 imu1/imu2 这种固定编号）。'
                         '不传就还是显示 imu1/imu2...；传的数量可以比 --imu 少，没对应到的设备'
                         '照常显示 imuN。')
    ap.add_argument('--width', type=int, default=1280, help='最终输出/写入视频的分辨率宽，默认 1280（720p）')
    ap.add_argument('--height', type=int, default=720, help='最终输出/写入视频的分辨率高，默认 720（720p）')
    ap.add_argument('--capture-width', type=int, default=0,
                    help='向摄像头请求的原生采集分辨率宽，默认0=跟--width一样。广角摄像头直接请求'
                         '较低分辨率时驱动常给裁切画面而非等比缩小，想保住完整广角视野就填原生高'
                         '分辨率（比如2K是2560），配合--capture-height，脚本采集后会用软件缩放到'
                         '--width/--height 输出。')
    ap.add_argument('--capture-height', type=int, default=0,
                    help='向摄像头请求的原生采集分辨率高，默认0=跟--height一样。见 --capture-width。')
    ap.add_argument('--backend', choices=['auto', 'dshow', 'msmf', 'any'], default='auto',
                    help='OpenCV 打开摄像头用的后端，默认 auto（Windows上自动用MSMF），所有摄像头统一'
                         '用这一个设置。MSMF 在实测中1080p/720p的真实fps比DSHOW准确得多（DSHOW有的'
                         '分辨率下请求的30/60fps实际只能跑5~10fps）；如果某台摄像头在MSMF下自动对焦/'
                         '白平衡等UVC控制属性不生效，改用 --backend dshow 单独调一次（--show-settings'
                         '-dialog 也只支持dshow），调好之后驱动通常会记住，换回默认MSMF往往还生效。')
    ap.add_argument('--fourcc', default='MJPG',
                    help='摄像头像素格式，默认 MJPG（高分辨率下大多数USB2.0摄像头只支持MJPG，'
                         '不显式指定可能导致OpenCV协商到裁切/不完整画面的格式）')
    ap.add_argument('--autofocus', choices=['on', 'off'], default='on', help='是否开启自动对焦（默认on）')
    ap.add_argument('--auto-wb', choices=['on', 'off'], default='on', help='是否开启自动白平衡（默认on）')
    ap.add_argument('--show-settings-dialog', action='store_true',
                    help='打开摄像头驱动原生的属性设置对话框（仅Windows+dshow有效，会给每一路摄像头'
                         '各弹一次，模态对话框会卡住直到关掉），效果等同于Windows相机App里调白平衡/'
                         '曝光/对焦——部分摄像头驱动不支持OpenCV转发这些控制属性时用这个手动调')
    ap.add_argument('--cam-fps', type=int, default=20, help='摄像头目标帧率，默认 20')
    ap.add_argument('--duration', type=float, default=0, help='录制时长（秒），0=实时模式不保存')
    ap.add_argument('--warmup-sec', type=float, default=5.0, help='预热时长（秒），默认 5，设 0 关闭')
    ap.add_argument('--video-crf', type=int, default=28, help='H.264 CRF，默认 28')
    ap.add_argument('--out-dir', default='data', help='输出目录，默认 data/')
    ap.add_argument('--scan-timeout', type=float, default=8.0, help='BLE 扫描超时（秒），默认 8')
    ap.add_argument('--reconnect-max-backoff', type=float, default=300.0,
                    help='设备一直连不上时，重连间隔按2→4→8→...指数退避的封顶秒数，默认300秒'
                         '（5分钟）。长时间信号差不会让重试间隔无限缩短，避免频繁反复扫描把'
                         'Windows蓝牙栈拖垮（症状：整个蓝牙适配器搜不到任何设备，得重启电脑才能'
                         '恢复）；长时间无人值守录制（比如整晚8小时以上）建议保持默认或调更高。')
    ap.add_argument('--no-save-overlay', action='store_true', help='保存干净视频（不含叠加信息）')
    ap.add_argument('--no-imu-sync', action='store_true', help='关闭事件驱动同步，改用固定定时器抓帧')
    ap.add_argument('--overlay-alpha', type=float, default=0.45,
                    help='画面上常态叠加信息（时间/机位/各设备Hz）的不透明度，0~1，默认 0.45。'
                         '设 1 就是完全不透明。MISSING 和摄像头掉线的告警不受这个影响，始终不透明')
    ap.add_argument('--show-imu-values', action='store_true',
                    help='画面上显示每个IMU设备的实时6轴数值（加速度+角速度），默认不显示（比较占'
                         '画面）；只在需要肉眼确认设备有没有戴好、是不是在动的时候临时打开。')
    ap.add_argument('--show-frame-info', action='store_true',
                    help='画面上显示同步tick序号(#frame_idx)和这一段已录时长(t=...s)，默认不显示'
                         '（平时看画面用不上）；排查丢帧/对齐问题时临时打开。')
    ap.add_argument('--resample-hz', type=float, default=25.0,
                    help='录制结束后把每个设备的原始IMU流水降采样到该频率，默认25Hz')
    ap.add_argument('--resample-only', action='store_true',
                    help='只保留各摄像头x设备的降采样版文件，删除原始的 {base}_camN.mp4/.csv/_meta.csv/_raw.csv')
    ap.add_argument('--no-resample', action='store_true',
                    help='跟 --resample-only 相反：完全跳过降采样这一步，不生成任何 '
                         '{base}_camX_imuY_resampled{HZ}hz.mp4/.csv 配对文件，只保留原始的 '
                         '{base}_camN.mp4/.csv/_meta.csv/_{imu}_raw.csv（想留原始IMU数据、不需要'
                         '降采样配对文件时用这个）。跟 --resample-only 互斥。')
    ap.add_argument('--loop', action='store_true',
                    help='循环录制模式：每段 --duration 秒，录完自动开始下一段，直到按 Q/ESC 或 Ctrl+C 才停止')
    ap.add_argument('--align-hourly', action='store_true',
                    help='按整点对齐分段，不用 --duration 固定秒数：不管什么时候开始录制，第一段只录到'
                         '下一个整点为止（比如11:23开始，第一段到12:00:00结束），之后每段整整一小时'
                         '（12:00→13:00→14:00...），配合 --loop 就能一直按小时切文件。跟 --duration 是'
                         '二选一：加了这个参数 --duration 会被忽略；不加这个参数，--duration 的固定秒数'
                         '用法完全不受影响。')
    ap.add_argument('--wall', action='store_true',
                    help='监控墙：几路画面拼成一张大图、一个窗口看齐，点一下某一格放大、再点还原。\n'
                         '比一路一个窗口便宜得多：一次 imshow（而不是 N 次）、先缩小再拼、'
                         '按自己的节奏刷（见 --wall-fps）。**不影响录像**——录下来的分辨率、'
                         '帧率、内容跟墙开不开没关系，墙只是另外看一眼。')
    ap.add_argument('--wall-width', type=int, default=0, metavar='PX',
                    help='监控墙每一格多宽。默认 0 = 按屏幕大小自动铺满'
                         '（1080p 的 2x2 每格约 844 宽）。高度永远按原比例算，不拉伸。\n'
                         '帧率紧张就写死一个小值，比如 --wall-width 480；'
                         '像素搬运量按面积算，480 只有自动那档的三分之一。')
    ap.add_argument('--wall-fps', type=float, default=8.0, metavar='N',
                    help='监控墙每秒刷几次，默认 8。录制照旧 25fps，墙刷慢点人眼够用，'
                         '省下来的都是录制的余量。')
    ap.add_argument('--no-preview', action='store_true',
                    help='启动时不开预览窗口（默认是开着的，方便先认一遍哪路摄像头对着哪个单间）。'
                         '6 路 720p 的 imshow 加 waitKey 现场实测吃掉每 tick 30 多毫秒'
                         '（25fps 的预算一共才 40ms），认完之后就该关掉。'
                         '不管带不带这个参数，录制中都可以在终端敲 p + 回车 随时开关预览、'
                         'q + 回车 停止录制')
    ap.add_argument('--status-sec', type=float, default=60.0,
                    help='每隔多少秒打一行状态（tick 率 / 各摄像头占位帧比例 / 各 IMU 采样率）。'
                         '默认 60，设 0 关掉。无人值守跑一整夜时靠它回看日志，不用翻视频画面')
    ap.add_argument('--profile', action='store_true',
                    help='每 5 秒打印一次每个 tick 各环节的平均耗时（读摄像头/画叠加/写给ffmpeg/'
                         '显示窗口/waitKey）。帧率上不去时用它定位瓶颈，别靠猜')
    ap.add_argument('--imu-label', action='append', default=[], metavar='imuN',
                    help='每个设备在文件名/列名里用的编号，顺序跟 --imu 一一对应，'
                         '例如 --imu-label imu9 --imu-label imu11。不传就按位置排 imu1、imu2…'
                         '\n'
                         '为什么需要：位置序号是每个场地各自从 1 开始的，两个场地的文件名会撞。'
                         '狗场的第一个设备叫 imu1，影棚的第一个也叫 imu1，而平台那边是靠文件名里的'
                         'imu 号去认是哪只狗的（狗档案登记的是全局唯一的 IMU1..IMU20）——撞了就会把'
                         '一个场地的数据算到另一个场地的狗身上，皮肤评估那张按（日期,imu,来源）'
                         '唯一的表还会直接撞行写不进去。')
    ap.add_argument('--pair', action='append', default=[], metavar='camN:imuM',
                    help='只生成这些 cam x imu 配对，可重复传，例如 --pair cam1:imu1 --pair cam2:imu2。'
                         '不传就按老规矩全排列。'
                         '狗场那种「一间一狗一摄像头」的场地必须用它：cam_i 和 imu_i 是严格一一对应，'
                         '全排列出来 30/36 都是「A 房间的画面配 B 房间的狗」，纯废文件，还成倍占磁盘。'
                         '影棚那种一个大空间多只狗的场地不要传：哪路摄像头拍到哪只狗事先不知道，'
                         '全排列是有意义的')
    ap.add_argument('--no-precheck', action='store_true',
                    help='跳过开录前的设备预检。预检是为了避免"参数写错→录一整天空 CSV"，'
                         '只有确认设备稍后才会上线之类的特殊情况才该关掉')
    ap.add_argument('--day-suffix', default='',
                    help='按天分的子目录名后面加这个后缀，比如 --day-suffix _gouchang 就是 '
                         '2026_9_9_gouchang。\n'
                         '为什么要有：两个场地各自往同一个 NAS 传，日期目录是同一个，一个 '
                         '2026_9_9 里混着两个场地的东西，想确认某个场地今天录全了没有只能自己'
                         '按 imu 号挑。本地目录带上后缀之后，NAS 那边直接照搬同名目录，'
                         '少一处拼接就少一处能拼错的地方。只认 A-Z a-z 0-9 _ -。')
    ap.add_argument('--camera-hwid', action='append', default=[], metavar='camN:硬件ID子串',
                    help='按 Windows USB 硬件实例子串绑定摄像头（如 --camera-hwid cam4:7&18e21d43），'
                         '解决同型号多路 UVC 摄像头掉线重新枚举后 Windows 动态序号 0/1/2 漂移导致录串房间的问题。')
    ap.add_argument('--rotate', action='append', default=[], metavar='camN:角度',
                    help='把某一路画面转过来，比如 --rotate cam7:180。角度只认 0/90/180/270。\n'
                         '天花板上倒装的摄像头需要这个：不转的话画面是反的，标注时判断方向'
                         '（狗往哪边走、爪子往哪儿挠）更容易出错。\n'
                         '转在采集这一步，录进视频的就是转好的——后面标注、AI 推理、导出'
                         '看到的都一致，不用各自记得再转一次。')
    ap.add_argument('--probe', action='store_true',
                    help='只探测硬件能力（每路摄像头 + 各IMU设备当前实际输出频率），不录制，探测完直接退出')
    args = ap.parse_args()

    # 日志留存：终端照常打印，同时逐行带时间戳写进 logs/。录制是连着好几天跑的，
    # BLE 断连这类问题必须能回头翻几小时前发生了什么（见 log_setup.py）
    log_path = log_setup.setup(prefix='record_multicam')
    print(f'[日志] 本次输出同时写入: {log_path}')


    if args.day_suffix and not re.fullmatch(r'[A-Za-z0-9_-]+', args.day_suffix):
        # 这个后缀最终要落到 NAS 的目录名上，穿过 cygpath -w → robocopy → SMB →
        # 后端容器的挂载点。中间任何一环编码没对齐就是个乱码目录，而且几天后才会
        # 从平台上样本数不对发现。挡在建目录之前比事后收拾容易。
        print(f'--day-suffix 只能用 A-Z a-z 0-9 _ -，收到: {args.day_suffix!r}')
        sys.exit(1)

    if args.resample_only and args.no_resample:
        print('--resample-only 和 --no-resample 互斥（一个是"只留降采样版"，一个是"只留原始版"），只能选一个。')
        sys.exit(1)

    devices = []
    for i, spec in enumerate(args.imu, start=1):
        try:
            dev_type, ident = parse_imu_spec(spec)
        except ValueError as e:
            print(e)
            sys.exit(1)
        dog_name = args.dog_name[i - 1] if i - 1 < len(args.dog_name) else None
        label = args.imu_label[i - 1] if i - 1 < len(args.imu_label) else f'imu{i}'
        if not re.fullmatch(r'imu\d+', label):
            print(f'--imu-label 应该长这样：imu9，收到: {label!r}')
            sys.exit(1)
        devices.append(ImuDevice(dev_type, ident, label=label, display_name=dog_name))

    if args.imu_label and len(args.imu_label) != len(args.imu):
        # 只给一半更危险：没给的那些退回位置序号，一份录制里混着两套编号体系，
        # 事后根本看不出哪个 imu3 是哪个意思
        print(f'--imu-label 给了 {len(args.imu_label)} 个，但有 {len(args.imu)} 个设备——'
              f'要么全给，要么一个都不给')
        sys.exit(1)
    dup = [x for x in {d.label for d in devices} if [d.label for d in devices].count(x) > 1]
    if dup:
        print(f'设备编号重复: {", ".join(sorted(dup))}')
        sys.exit(1)

    # 摄像头的 label：默认还是按位置排 cam1..camN（老用法一个字不用改），
    # 给了 --camera-id 就用真实机位号。
    #
    # 为什么要有这个：狗场从一台电脑拆成两台之后，第二台只开 4 路，但那 4 路是
    # 4/5/6 号单间和 7 号公共区。按位置排的话它们会叫 cam1..cam4——而另一台
    # 电脑的 cam1 是 1 号单间。同一个 camN 在两台机器上指不同的房间，文件传到
    # NAS 上混在一起，谁也分不出来。**这跟设备编号按位置排那个坑是同一个**，
    # 那个已经栽过一次了（imu2 里装的是 5 号设备的数据）。
    if args.camera_id and len(args.camera_id) != len(args.camera):
        # 只给一半更危险：没给的退回位置序号，一份录制里混着两套编号
        print(f'--camera-id 给了 {len(args.camera_id)} 个，但有 {len(args.camera)} 路摄像头——'
              f'要么全给，要么一个都不给')
        sys.exit(1)
    cam_ids = args.camera_id or list(range(1, len(args.camera) + 1))
    if len(set(cam_ids)) != len(cam_ids):
        print(f'--camera-id 有重复: {cam_ids}')
        sys.exit(1)
    cam_label_list = [f'cam{n}' for n in cam_ids]
    cam_labels = set(cam_label_list)

    if args.probe:
        run_probe(args, args.camera, devices, cam_labels=cam_label_list)
        return

    pair_filter, errs = parse_pairs(args.pair, cam_labels, [d.label for d in devices])
    if errs:
        for e in errs:
            print(e)
        sys.exit(1)

    # 设备没到齐就别开录：录一整天出来 IMU 全是空 CSV，那一天补不回来。
    # 只在开录前拦一次，录起来之后掉线还是照常自动重连（狗跑远了要能恢复）。
    #
    # 放在打开摄像头**之前**：一是设备不齐就不用白白初始化三路 1080p；二是
    # OpenCV 打开摄像头会把主线程初始化成 Windows GUI(STA)，而 bleak 的 WinRT
    # 后端要求 MTA，之后再扫描会直接炸（Thread is configured for Windows GUI
    # but callbacks are not working）。precheck_devices 内部另起线程也躲开了
    # 这个问题，这里再顺手把顺序也摆对。
    if devices and not args.no_precheck:
        problems = precheck_devices(devices, scan_timeout=max(args.scan_timeout, 12.0))
        if problems:
            print('\n没有开始录制。改对 --imu 参数再来，或者加 --no-precheck 强行开录。')
            sys.exit(1)

    autofocus = {'on': True, 'off': False}.get(args.autofocus)
    auto_wb = {'on': True, 'off': False}.get(args.auto_wb)

    # --rotate cam7:180 → {'cam7': 180}
    rotate_of: dict[str, int] = {}
    for spec in args.rotate:
        label, _, ang = spec.partition(':')
        label = label.strip()
        if not re.fullmatch(r'cam\d+', label) or ang.strip() not in ('0', '90', '180', '270'):
            print(f'--rotate 应该长这样：cam7:180（角度只认 0/90/180/270），收到: {spec!r}')
            sys.exit(1)
        rotate_of[label] = int(ang)
    # 写错摄像头号不能静默忽略——画面照样是反的，而人以为已经转过来了
    bad = sorted(set(rotate_of) - cam_labels)
    if bad:
        print(f'--rotate 里这些摄像头不存在: {", ".join(bad)}；这次一共 {len(args.camera)} 路'
              f'（{", ".join(sorted(cam_labels, key=lambda x: int(x[3:])))}）')
        sys.exit(1)

    hwid_of: dict[str, str] = {}
    for spec in args.camera_hwid:
        label, _, hw = spec.partition(':')
        label, hw = label.strip(), hw.strip()
        if not re.fullmatch(r'cam\d+', label) or not hw:
            print(f'--camera-hwid 应该长这样：cam4:7&18e21d43，收到: {spec!r}')
            sys.exit(1)
        hwid_of[label] = hw
    bad_hw = sorted(set(hwid_of) - cam_labels)
    if bad_hw:
        print(f'--camera-hwid 里这些摄像头不存在: {", ".join(bad_hw)}')
        sys.exit(1)

    _specs = [(cam_label, cam_idx, hwid_of.get(cam_label, ''))
              for cam_idx, cam_label in zip(args.camera, cam_label_list)]
    _planned = _plan_win_camera_indices(_specs, _enum_msmf_video_symlinks() if hwid_of else None)
    cameras = [
        # 某一路打不开不再退出（CameraStream 自己进"断联"状态、写占位帧并重连）
        CameraStream(cam_idx, cam_label, args.width, args.height, args.cam_fps,
                     backend=args.backend, fourcc=args.fourcc,
                     autofocus=autofocus, auto_wb=auto_wb,
                     capture_width=args.capture_width, capture_height=args.capture_height,
                     show_settings_dialog=args.show_settings_dialog,
                     rotate=rotate_of.get(cam_label, 0),
                     hwid=hwid_of.get(cam_label, ''),
                     pre_resolved=pre_res if hwid_of else None)
        for (cam_idx, cam_label), pre_res in zip(zip(args.camera, cam_label_list), _planned)
    ]
    for _c in cameras:
        _c._peers = cameras

    t = None
    if devices or cameras:
        t = threading.Thread(target=ble_thread_main,
                             args=(devices, args.scan_timeout, args.reconnect_max_backoff, cameras), daemon=True)
        t.start()
        if devices:
            print('等待 BLE 连接中...')
            time.sleep(2.0)

    run_cameras(args, cameras, devices, pair_filter)

    stop_event.set()
    if t is not None:
        t.join(timeout=3.0)


if __name__ == '__main__':
    main()
