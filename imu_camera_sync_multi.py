# -*- coding: utf-8 -*-
"""
一个摄像头 + 多个 IMU 设备 同步采集脚本
==========================================

跟 imu_camera_sync.py 是同一套思路（VFR 视频写入、事件驱动对齐、真实数据
缺口不外推），扩展成支持同时连接多台 IMU 设备（WitMotion 和/或 HICC 混用
都可以），每台设备独立记录，共用同一路摄像头画面。

现已补齐 imu_camera_sync.py 里的全部高级选项：--loop / --resample-hz /
--probe / --resample-only / --no-save-overlay / --no-imu-sync。

用法:
    # 一个摄像头 + 2 个 WitMotion 设备
    python imu_camera_sync_multi.py --imu wit=WTSDCL1 --imu wit=WTSDCL2 --duration 60

    # 1个 WitMotion + 1个 HICC（HICC 必须用 MAC 地址）
    python imu_camera_sync_multi.py --imu wit=WTSDCL --imu hicc=EA:CB:3E:CF:00:1A --duration 60

    # WitMotion 也可以直接用 MAC 地址指定（自动识别，不用连大小写名字模糊匹配）
    python imu_camera_sync_multi.py --imu wit=D5:34:E2:B9:6F:32 --imu hicc=EA:CB:3E:CF:00:1A --duration 60

    # 探测硬件能力：摄像头 + 每个 IMU 设备当前实际输出频率
    python imu_camera_sync_multi.py --imu wit=WTSDCL --imu hicc=EA:CB:3E:CF:00:1A --probe

    # 每个设备都降采样到16Hz，只保留降采样版文件，循环录制每段3分钟
    python imu_camera_sync_multi.py --imu wit=WTSDCL --imu hicc=EA:CB:3E:CF:00:1A \
        --duration 180 --resample-hz 16 --resample-only --loop

--imu 可重复传，每个设备格式为 "类型=标识"：
    wit=<名称关键字或MAC地址>   （自动识别标识是不是 MAC 格式）
    hicc=<MAC地址>              （HICC 必须用 MAC 地址）
第一个 --imu 对应 imu1，第二个对应 imu2，以此类推（输出列名/文件名用这个编号）。

输出:
    {base}.mp4                              视频（VFR，含叠加信息）
    {base}.csv                              每帧一行，列为 timestamp, imu1_acc_x...imu1_gyro_z,
                                             imu2_acc_x...imu2_gyro_z ...（按 --imu 顺序）
    {base}_meta.csv                         每帧一行，每个设备的 lag_ms/missing/hz 等对齐信息
    {base}_imu1_raw.csv, {base}_imu2_raw.csv...  各设备的原始 IMU 全量流水（不受摄像头帧率影响）
    {base}_imu1_resampled{HZ}hz.csv/.mp4...      每个设备各自的降采样 CSV + 配对视频副本
                                                  （--resample-hz 指定目标频率，默认 25）
"""

import log_setup
import argparse
import asyncio
import gc
import socket
import csv
import os
import re
import shutil
import sys
import threading
import time
from collections import deque
from datetime import datetime

try:
    import cv2
except ImportError:
    print('缺少 opencv-python，请先安装: pip install opencv-python')
    sys.exit(1)

try:
    from bleak import BleakClient, BleakScanner
except ImportError:
    print('缺少 bleak，请先安装: pip install bleak')
    sys.exit(1)

from imu_camera_sync import (
    _FfmpegVfrSink, _Cv2CfrSink, _measure_actual_fps, probe_camera, resample_raw_imu,
)

# 名字匹配规则跟各种小工具共用一份（见 ble_utils.match_by_name 的说明）
from ble_utils import match_by_name
import bt_adapter_reset

_MAC_RE = re.compile(r'^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$')

stop_event = threading.Event()
# 任意一个设备来了新样本就 set，用于事件驱动抓帧（--no-imu-sync 可关闭改回固定定时器）
_new_sample_event = threading.Event()

def _warn_label_mismatch(device, ble_device):
    """
    连上之后核对一次：设备广播的名字（WT9、WT11…）跟配置里声明的编号对不对得上。

    为什么值得做：文件名里的 imu 号决定平台把这段数据算到哪只狗身上，而这个号是
    人在场地配置里填的。填错了没有任何症状——录像照录、数据照写，只是从此以后
    这只狗的数据都记在别的狗名下，几周后从指标上看出不对时已经没法回溯了。
    设备名本身就带号，连上就能核，没有理由不核。

    只警告不中断：WT<数字> 这个命名约定不是硬性的（可能有设备没改名，或者用了
    别的命名法），为这个把整场录制拦下来代价太大。真对不上的时候，日志里这几行
    就是唯一的线索。
    """
    name = (getattr(ble_device, 'name', None) or '').strip()
    m = re.fullmatch(r'WT(\d+)', name, re.IGNORECASE)
    if not m:
        return          # 没按 WT<数字> 命名，核不了，不吭声
    lbl = re.fullmatch(r'imu(\d+)', device.label)
    if not lbl:
        return
    dev_no, lbl_no = int(m.group(1)), int(lbl.group(1))
    if dev_no != lbl_no:
        print(f'[{device.label}] ⚠ 编号对不上：配置说这是 {device.label}，'
              f'实际连上的设备广播名是 {name}（即 imu{dev_no}）')
        print(f'[{device.label}]   文件名会写成 {device.label}，平台按这个号认是哪只狗——'
              f'填错就是把数据记到别的狗名下')
        print(f'[{device.label}]   去 sites/<场地>.env 核一下这一项的编号和 MAC')


class SharedScanner:
    """
    整个录制过程共用一个常驻的 BLE 扫描器，取代"每个设备的重连协程各自反复
    开关自己的扫描会话"这种模式。

    背景：之前每次重连尝试都会新建一个 BleakScanner、start()、扫一段时间、
    stop()，长时间跑（尤其信号一直不好的设备，每隔几秒就重来一次）会让
    Windows 的蓝牙(WinRT)栈反复被"开关扫描"折腾，积累几小时后容易把系统
    蓝牙服务拖到假死，只能重启电脑才能恢复；退避重试（拉长重连间隔）能减少
    这种折腾的频率，但代价是设备真的恢复信号后，最多要等到退避封顶那么久
    才会被发现，不够快。

    这里换一种做法：整个进程只 start() 一次扫描器，之后一直被动收听广播
    （detection_callback 只是更新一个内存字典，不产生额外的蓝牙操作），
    直到录制结束才 stop()。各设备的重连循环不再自己发起扫描，只是频繁地
    （比如每秒）查一下这个内存字典里有没有匹配自己的广播——这是纯内存操作，
    没有任何蓝牙栈开销，可以查得很勤，几乎在设备一恢复广播的瞬间就能发现；
    同时因为全程只有一个扫描会话在跑，不管一个设备"没电"多少个小时，都不会
    再产生额外的蓝牙栈负担。
    """

    # 常驻扫描器在 Windows(WinRT) 上跑久了会"悄悄死掉"：watcher 被系统 abort 之后
    # 不再回调 detection_callback，但 Python 这边没有任何异常，_seen 字典就此
    # 冻结，find() 永远查不到新广播——表现就是"设备信号明明好了，却再也连不上，
    # 只有重启命令（等于重建扫描器）才行"。所以加一个看门狗：超过这么久一个
    # 广播都没收到（几只狗的项圈都在附近时正常每秒都有广播），就把扫描器
    # 停掉重建。
    STALL_RESTART_S = 90.0

    # 重建之间的最小间隔：四个设备的重连协程可能同时判定"该重建了"，不加冷却
    # 会连着重建好几次，每次都清空 _seen、动一次蓝牙栈，反而更难恢复。
    RESTART_COOLDOWN_S = 30.0
    # 有设备正连着、数据在进（适配器明明活着）时，看门狗重建的间隔往上翻倍到这个上限。
    #
    # 2026-11-12 狗场1/2 每天死机 / WiFi 蓝牙一起掉：每只狗两个项圈，充电那组拿去了别的屋子，
    # 整天收不到；戴着那组连着、连着的设备不广播——于是「有设备掉线 + 90 秒没广播」一直成立，
    # 每 90 秒重建一次扫描器，每 3 次没广播又「判定适配器假死」去禁用 / 启用适配器（15 分钟一次，
    # 一天近百次）。笔记本那种 WiFi + 蓝牙一体的网卡经不起这么拔插，WiFi 跟着掉、整机卡死。
    # 数据在进就说明适配器是好的：不复位，重建也越来越稀。
    #
    # 上限 5 分钟，不能更长：狗出去遛一小时回来、每天换一组项圈，靠的都是**扫描器收到广播就立刻连**
    # （纯内存查表，不碰蓝牙栈，几秒内就连上）。扫描器要是在 WinRT 上悄悄死了，这个间隔就是
    # 「回来了却连不上」的最长等待。重建扫描器只是停 / 启一次监听，很轻；重的是盲连（见 ABSENT_CALM_INTERVAL_S）
    STALL_MAX_S = 300.0

    def __init__(self, max_age_s: float = 15.0):
        self.max_age_s = max_age_s
        self._seen: dict[str, tuple[object, float]] = {}  # 地址(大写) -> (BLEDevice, 最后见到的时间)
        self._rssi: dict[str, tuple[float, float]] = {}   # 地址(大写) -> (RSSI dBm, 最后见到的时间)
        self._scanner = None
        self.last_detect = time.monotonic()
        self.restarts = 0
        self._restart_lock = asyncio.Lock()
        # 全局 BLE 握手互斥锁：Windows WinRT / 蓝牙芯片硬件同一时刻只能处理 1 个 GATT 握手，
        # 多路并发 connect() 是把蓝牙适配器打进假死的第一大杀手；串行排队 + 0.8s 喘息彻底杜绝。
        self.connect_lock = asyncio.Lock()
        self.CONNECT_GAP_S = 0.8
        self._last_restart = 0.0
        self._last_match_err = None
        # 重建扫描器救不回来的那种（整个适配器假死，一条广播都收不到）：复位适配器。
        # 见 bt_adapter_reset.py。这里只数"连着几次重建之间一条广播都没有"
        self.reset_policy = bt_adapter_reset.ResetPolicy()
        self._reset_unavailable_said = False
        # 适配器活着的证据：有设备连着在收数据（watchdog 里设成看设备的函数）
        self._alive_fn = None
        # 看门狗当前的重建门槛（见 STALL_MAX_S）
        self.stall_limit_s = self.STALL_RESTART_S

    def data_flowing(self) -> bool:
        """有设备连着（在收数据）= 适配器是好的。"""
        try:
            return bool(self._alive_fn and self._alive_fn())
        except Exception:  # noqa: BLE001
            return False

    def _on_detect(self, device, _adv_data):
        now = time.monotonic()
        addr = device.address.upper()
        self._seen[addr] = (device, now)
        rssi = getattr(_adv_data, 'rssi', None)
        if rssi is None:
            rssi = getattr(device, 'rssi', None)
        if isinstance(rssi, (int, float)):
            self._rssi[addr] = (float(rssi), now)
        self.last_detect = now
        self.reset_policy.on_advert()
        self.stall_limit_s = self.STALL_RESTART_S

    def resolve_mac(self, ident: str | None) -> str | None:
        """按设备名（如 WT10）从已扫描到的广播缓存中解析真实 MAC 地址。"""
        if not ident:
            return None
        raw = str(ident).strip()
        if not raw or raw.lower() == "unknown":
            return None
        if raw.upper() in self._seen:
            return raw.upper()
        try:
            dev, _err = match_by_name(raw, self._seen.values())
            if dev is not None and getattr(dev, "address", None):
                return str(dev.address).upper()
        except Exception:
            pass
        return None

    def get_rssi(self, address: str | None, max_age_s: float = 15.0) -> float | None:
        if not address:
            return None
        raw = str(address).strip()
        if not raw or raw.lower() == "unknown":
            return None
        rec = self._rssi.get(raw.upper())
        if rec is None:
            resolved = self.resolve_mac(raw)
            if resolved:
                rec = self._rssi.get(resolved)
        if rec is None:
            return None
        val, ts = rec
        if time.monotonic() - ts > max_age_s:
            return None
        return val

    async def start(self):
        self._scanner = BleakScanner(detection_callback=self._on_detect)
        await self._scanner.start()
        self.last_detect = time.monotonic()

    async def stop(self):
        if self._scanner is not None:
            try:
                await self._scanner.stop()
            except Exception:
                pass
            self._scanner = None

    async def restart(self, reason: str):
        # 同一时刻只允许一个重建在跑；刚重建过就跳过（几个设备会同时来敲门）
        async with self._restart_lock:
            since = time.monotonic() - self._last_restart
            if self._scanner is not None and since < self.RESTART_COOLDOWN_S:
                return
            await self._restart_locked(reason)

    async def _restart_locked(self, reason: str):
        self._last_restart = time.monotonic()
        self.restarts += 1
        if self.data_flowing():
            # 有设备在收数据：适配器好好的，收不到广播只是因为掉线那几个真不在。不往「该复位了」上数
            self.reset_policy.on_advert()
        else:
            self.reset_policy.on_restart()
        print(f'[扫描器] {reason}，重建 BLE 扫描器（第 {self.restarts} 次）')
        await self.stop()
        # 旧扫描器缓存的 BLEDevice 对象跟着作废，等新扫描器重新收到广播再用
        self._seen.clear()
        # 连着几次重建都一条广播没有：扫描器重建治不了，是适配器本身假死了（狗场 2 那种
        # "扫不到任何设备、只有重启电脑才好"）。禁用再启用适配器，等于拔插一次
        if self.reset_policy.should_reset(time.monotonic()):
            await self._reset_adapter()
        await asyncio.sleep(1.0)
        try:
            await self.start()
        except Exception as e:
            print(f'[扫描器] 重建失败: {e}，稍后再试')
            self._scanner = None

    async def _reset_adapter(self):
        n = self.reset_policy.restarts_without_advert
        # 优先使用安全版 WinRT 官方蓝牙软开关（Off -> 3s -> On）：不碰 USB 驱动、绝不导致 Code 43，6 秒唤醒 HCI 假死
        if bt_adapter_reset.soft_toggle_enabled() and bt_adapter_reset.is_windows():
            print(f'[蓝牙] 连着 {n} 次重建扫描器都零广播，执行安全 WinRT 蓝牙软开关（Off→3s→On，不硬切驱动）…')
            self.reset_policy.on_reset(time.monotonic())
            ok_st, msg_st = await asyncio.to_thread(bt_adapter_reset.soft_toggle_radio)
            print(f'[蓝牙] WinRT 软开关结果: ok={ok_st} ({msg_st})')
            if ok_st:
                return
        ok, why = bt_adapter_reset.available()
        if not ok:
            # 做不了就只说一次，别每 90 秒刷一行
            if not self._reset_unavailable_said:
                self._reset_unavailable_said = True
                print(f'[蓝牙] 连着 {n} 次重建扫描器都一条广播没收到，像是适配器假死；'
                      f'本来该自动复位适配器，但做不了：{why}。人工处理：设备管理器里把蓝牙适配器禁用再启用，或重启电脑')
            return
        self.reset_policy.did_reset(time.monotonic())
        # 复位要一分钟上下（PowerShell 起来 + 禁用 + 启用），放线程里，别把事件循环
        # 和别的设备协程一起挂住
        try:
            done, msg = await asyncio.to_thread(
                bt_adapter_reset.reset_adapter, f'连着 {n} 次重建扫描器都一条广播没收到（第 {self.reset_policy.resets} 次复位）')
        except Exception as e:  # noqa: BLE001 复位本身出错不能把扫描器线程带死
            done, msg = False, str(e)
        print(f'[蓝牙] 适配器复位{"完成" if done else "失败"}：{msg}')
        if done:
            # 驱动重新枚举要几秒，太早 start 扫描器会报"没有适配器"
            await asyncio.sleep(5.0)

    def evict(self, address: str):
        """某个缓存的 BLEDevice 连接失败后把它踢掉：这个对象可能已经是陈旧的
        句柄（设备离线很久之后又回来），强制等一条新广播拿新对象再连。"""
        self._seen.pop(address.upper(), None)

    async def watchdog(self, devices: list):
        """每 5 秒检查一次扫描器还活着没（见 STALL_RESTART_S 的说明）。只在有设备
        掉线等着重连时才管——全部设备都连着的时候它们不再广播，收不到广播是
        正常的，不用重建。"""
        wit = [d for d in devices if d.dev_type == 'wit']
        self._alive_fn = lambda: any(getattr(d, 'connected', False) for d in wit)
        while not stop_event.is_set():
            await asyncio.sleep(5.0)
            if all(getattr(d, 'connected', False) for d in wit):
                self.last_detect = time.monotonic()
                self.stall_limit_s = self.STALL_RESTART_S
                continue
            stalled = time.monotonic() - self.last_detect
            if self._scanner is None or stalled >= self.stall_limit_s:
                flowing = self.data_flowing()
                await self.restart(f'有设备掉线等重连，但 {stalled:.0f}s 没收到任何 BLE 广播'
                                   + ('（别的设备数据照常在进，适配器没事，下次隔久一点）' if flowing else '')
                                   if self._scanner else '扫描器不存在')
                self.last_detect = time.monotonic()
                self.stall_limit_s = next_stall_limit(self.stall_limit_s, flowing,
                                                      self.STALL_RESTART_S, self.STALL_MAX_S)

    def find(self, name_filter: str = None, address: str = None):
        """在最近 max_age_s 秒内见过的广播里找匹配的设备，找不到返回 None
        （不会阻塞、不会发起任何蓝牙操作，纯内存查找）。"""
        now = time.monotonic()
        if address:
            entry = self._seen.get(address.upper())
            if entry and now - entry[1] <= self.max_age_s:
                return entry[0]
            return None
        if name_filter:
            fresh = [(dev, ts) for dev, ts in self._seen.values() if now - ts <= self.max_age_s]
            dev, err = match_by_name(name_filter, fresh)
            if err:
                # 每次重连都会走到这儿，不限流的话一秒刷一屏。只在说法变了时再喊一次
                if err != self._last_match_err:
                    print(f'[BLE] {err}')
                    self._last_match_err = err
                return None
            if dev is not None and dev.name and dev.name.lower() != name_filter.lower():
                # 名字对不严实但只有它一个候选，还是连上——写半截名字（WT901BLE68
                # 只写 WT901）是常见用法。但要说一声：万一是想连 WT1 而现场只有
                # WT10，不吭声就等于悄悄连错设备，数据会记到别的狗名下
                warn = f'"{name_filter}" 没有同名设备，按包含匹配连的是 {dev.name}({dev.address})'
                if warn != self._last_match_err:
                    print(f'[BLE] {warn}')
                    self._last_match_err = warn
            return dev
        return None

    def snapshot(self):
        """当前还新鲜的广播，(设备, 时间) 列表。开录前的预检要用。"""
        now = time.monotonic()
        return [(dev, ts) for dev, ts in self._seen.values() if now - ts <= self.max_age_s]

# 原始IMU流水csv的表头：timestamp 是格式化时间字符串（跟降采样输出的
# timestamp 列格式一致，%Y-%m-%d %H:%M:%S.fff），给人看/直接拖进 Label
# Studio 用。resample_raw_imu() 需要的 epoch 毫秒数改从这一列反解析
# （datetime.strptime），不再单独存一份 pc_ms 数值列（仍兼容旧版两列都有的
# raw.csv，见 imu_camera_sync.py 的 resample_raw_imu()）。
RAW_CSV_HEADER = ['timestamp', 'acc_x', 'acc_y', 'acc_z', 'gyro_x', 'gyro_y', 'gyro_z']


def _fmt_pc_ms(pc_ms: float) -> str:
    return datetime.fromtimestamp(pc_ms / 1000.0).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]


class ImuDevice:
    """一个 IMU 设备的独立状态：接收缓冲、Hz 统计、原始流水日志。"""

    def __init__(self, dev_type: str, ident: str, label: str, display_name: str = None):
        self.dev_type = dev_type
        self.ident = ident
        self.label = label
        # display_name: 画面叠加信息里显示的名字，默认跟 label（imu1/imu2...）
        # 一样；--dog-name 可以把它换成"bibi"这种好认的名字，只影响画面显示，
        # 不影响文件名/CSV列名（那些还是用 label，保证跟以前的命名规则兼容）。
        self.display_name = display_name or label
        self.mac = 'unknown'
        self.buffer: deque = deque(maxlen=500)
        self.lock = threading.Lock()
        self.hz_window: list[float] = []
        self.hz_lock = threading.Lock()
        self.raw_writer = None
        self.raw_lock = threading.Lock()
        self.last_sample_ts = 0.0  # 最近一条样本的 time.time()，连接假死检测用
        self.connected = False

    def push(self, row: dict):
        now = time.time()
        self.last_sample_ts = now
        with self.lock:
            self.buffer.append(row)
        with self.hz_lock:
            self.hz_window.append(now)
        with self.raw_lock:
            if self.raw_writer is not None:
                self.raw_writer.writerow([
                    _fmt_pc_ms(row['pc_ms']),
                    f"{row['acc_x']:.6f}", f"{row['acc_y']:.6f}", f"{row['acc_z']:.6f}",
                    f"{row['gyro_x']:.6f}", f"{row['gyro_y']:.6f}", f"{row['gyro_z']:.6f}",
                ])
        _new_sample_event.set()

    def set_raw_writer(self, writer):
        with self.raw_lock:
            self.raw_writer = writer

    def current_hz(self) -> float:
        now = time.time()
        cutoff = now - 1.0
        with self.hz_lock:
            while self.hz_window and self.hz_window[0] < cutoff:
                self.hz_window.pop(0)
            return float(len(self.hz_window))

    def find_nearest(self, cam_ts_ms: float, max_lag_ms: float):
        with self.lock:
            if not self.buffer:
                return None, float('inf'), True
            best = min(self.buffer, key=lambda r: abs(r['pc_ms'] - cam_ts_ms))
        lag = abs(best['pc_ms'] - cam_ts_ms)
        return best, lag, lag > max_lag_ms


# ── BLE 连接（每个设备一个协程，同一个事件循环里并发跑） ────────────────────

# 认定"这个设备不在"之后，重建扫描器的间隔下限。**不是停止重建**——
#
# 这条是修一个真实故障：影棚 ALL_DEVICES=1 通宵录，某个设备信号断了之后
# 一整天再也连不上，只有杀掉命令重新跑才能连上。
#
# 原来的写法是「为这个设备重建扫描器满 3 次还收不到广播，就永久不再为它重建」
# （MAX_RESCANS_FOR_ABSENT）。那条的出发点没错：充电座上那几个设备本来就不
# 广播，每个各自每 10 分钟要求重建一次，通宵下来就是每两分钟动一次蓝牙栈。
#
# 但"永久"是错的，而且正好卡死在它要治的那个病上：**广播收不到的原因之一
# 就是本机蓝牙栈留着陈旧的连接/配对记录**，而能解开它的动作恰恰是重建。
# 于是——收不到广播 → 放弃重建 → 更收不到广播，一天都出不来。那个放弃标志
# 只在"收到广播"时才撤销，而广播永远不会来。
#
# 正确的做法是**拉长，不放弃**：半小时一次，八个设备全缺席也才每 3.75 分钟
# 动一次蓝牙栈（而且 SharedScanner 的 30 秒冷却会把同时来敲门的合并成一次），
# 比原来每两分钟一次轻得多，又保留了恢复的可能。
ABSENT_RESCAN_MIN_INTERVAL_S = 1800.0

# 长时间收不到广播时，隔多久盲连一次（直接按 MAC 连，不等广播）。
#
# 为什么需要它：重启命令之所以每次都能救回来，一半是因为扫描器重建了，另一半
# 是因为**重新发起了一次连接**——BlueZ/WinRT 里那条陈旧的连接记录，是被新的
# connect 请求清掉的，不是被扫描清掉的。光重建扫描器治不了这一种。
#
# 间隔跟重建扫描器取一样的半小时。算一笔账：影棚 ALL_DEVICES=1 八个设备，
# 充电座上通常缺五个，每个每半小时一次重建 + 一次盲连，全天合起来大约每 3
# 分钟一次蓝牙操作，其中一半是比重建轻得多的 connect 尝试——比原来那种
# 「每两分钟一次重建」轻，而且换回了"设备能自己回来"这件事。
#
# 代价是恢复最慢要等半小时。跟原来的"要等到人去重启命令"（现场是一整天）
# 比，这个代价可以接受。
BLIND_CONNECT_INTERVAL_S = 1800.0
# 「别的设备数据照常在进、这个设备已经缺席很久」时，重建扫描器 / 盲连都放慢到这个间隔。
#
# 2026-11-13 狗场1/2：充电那组项圈拿去了别的屋子，6 个整天不在，每个每半小时一次重建 + 一次盲连，
# 一台电脑一天几百次蓝牙操作（盲连在 WinRT 上会挂一个连不上的连接请求），之后那两台天天要重启、
# WiFi 蓝牙适配器一起卡死。别的设备在收数据 = 适配器好好的，缺席的那几个多半就是真不在，
# 两小时问一次足够（拿回来最多晚两小时连上；重启录制立刻就连）
ABSENT_CALM_INTERVAL_S = 7200.0


def next_rescan_after(current_s: float, rescans_done: int, scanner_alive: bool,
                      max_rescans: int, cap_s: float,
                      floor_s: float = ABSENT_RESCAN_MIN_INTERVAL_S) -> float:
    """这次重建之后，下一次隔多久再重建。

    没到次数上限时照旧翻倍（2 分钟 → 4 → 8 … 封顶 cap_s）；判定"设备多半真不在"
    之后跳到 floor_s 这个长间隔——**但绝不返回无穷大**，永久放弃正是那个
    "一天都连不上"的成因。
    """
    doubled = min(current_s * 2, cap_s)
    if rescans_done >= max_rescans and scanner_alive:
        return max(doubled, floor_s)
    return doubled


def next_stall_limit(current_s: float, data_flowing: bool, base_s: float, max_s: float) -> float:
    """看门狗重建之后，下一次要等多久没广播才再重建。

    有设备在收数据（适配器活着）：翻倍，最多 max_s——掉线那几个多半真不在（充电座在别的屋子），
    每 90 秒折腾一次蓝牙栈只会把适配器折腾坏。一个设备都没连着：保持 base_s，扫描器可能真死了。"""
    if not data_flowing:
        return base_s
    return min(max_s, max(base_s, current_s) * 2)


def should_blind_connect(since_blind_s: float, have_mac: bool,
                         interval_s: float = BLIND_CONNECT_INTERVAL_S) -> bool:
    """收不到广播的时候，该不该直接按 MAC 盲连一次。

    没有 MAC 就没法盲连（只知道名字的设备，名字是从广播里读的）。这是场地
    配置里"MAC 补齐只是为了设备改名还能认出来"之外的第二个理由。
    """
    return have_mac and since_blind_s >= interval_s


def _ble_self_heal_enabled() -> bool:
    """单设备 WinRT 句柄自愈灰度开关：默认仅在影棚主机 DESKTOP-82JAHLP 启用，
    狗场主机保持原逻辑不变；也可通过环境变量 BLE_SELF_HEAL=1/0 显式开关。"""
    v = os.environ.get("BLE_SELF_HEAL", "").strip()
    if v in ("1", "true", "True"):
        return True
    if v in ("0", "false", "False"):
        return False
    return socket.gethostname().upper() == "DESKTOP-82JAHLP"


async def _wait_bounded(coro, timeout_s: float):
    """硬超时 await：即使 Windows WinRT IAsyncOperation 拒绝响应 cancel，也绝不永久挂死协程或互斥锁。"""
    task = asyncio.create_task(coro)
    done, _ = await asyncio.wait((task,), timeout=timeout_s)
    if done:
        return task.result()
    task.cancel()
    task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
    await asyncio.wait((task,), timeout=0.5)
    raise asyncio.TimeoutError()


async def run_wit_device(device: ImuDevice, scanner: SharedScanner, reconnect_max_backoff: float = 300.0, roam=None):
    """
    自动重连：BLE 信号太差（比如项圈被狗压在身下）会导致连接被判定为真正
    断开，而不只是丢几个包。断开后不退出协程，而是从共享扫描器(SharedScanner)
    的内存字典里查这个设备的广播，找到了就重新连接，不断重试直到 stop_event
    被设置（--duration 到时或用户手动停止），这样信号恢复后能自动续上，
    不会一直卡在"最后一次断开前"的状态；设备一直不在（比如没电了）也不会
    额外消耗蓝牙栈资源——"找设备"这一步只是查内存字典，不发起任何蓝牙操作，
    可以查得很勤（1秒一次），设备一恢复广播基本能立刻发现，不用像"重新发起
    一次扫描"那样等一整个扫描窗口。
    """
    from wit_parse import DEFAULT_NOTIFY_CANDIDATES, DEFAULT_WRITE_CANDIDATES, CMD_READ_BATTERY, StreamingByteBuffer, parse_one_packet

    def on_data(_, data: bytearray, buf):
        pc_ms = time.time() * 1000.0
        for pkt in buf.feed(bytes(data)):
            p = parse_one_packet(pkt)
            if p is None:
                continue
            device.push({
                'pc_ms': pc_ms,
                'acc_x': p['acc'][0], 'acc_y': p['acc'][1], 'acc_z': p['acc'][2],
                'gyro_x': p['gyro'][0], 'gyro_y': p['gyro'][1], 'gyro_z': p['gyro'][2],
            })

    # 这里的退避只针对"设备已经通过广播确认在线，但连接握手/订阅Notify失败"
    # 这种情况——比"设备压根没开机/没电"少见得多，稍微退避一下即可，封顶值
    # 复用 reconnect_max_backoff（默认300秒），不会造成明显延迟。
    BASE_BACKOFF = 5.0
    MAX_BACKOFF = min(reconnect_max_backoff, 60.0)
    backoff = BASE_BACKOFF
    # 连接"看起来还在"但一直没有数据：WinRT 上设备信号断了有时不会触发
    # disconnected_callback，协程就永远卡在"已连接"的循环里等一个不会来的
    # 断开事件——表现也是"再也连不上，只能重启命令"。超过这么久没数据就主动
    # 断开重连。WitMotion 正常 50Hz，10 秒没一条肯定不对。
    NO_DATA_TIMEOUT_S = 10.0
    # 连接握手/订阅必须有超时。Windows(WinRT) 和 Linux(BlueZ) 都出现过 connect()
    # 或 start_notify() 永远不返回、也不抛异常的情况（设备离开一段时间后适配器
    # 状态错乱最容易触发）——
    # 协程就此永久卡死在这一行，外面的重连循环再也不会转，表现就是"信号明明恢复了
    # 却再也不自动重连，只能重启命令"。这是这个 bug 反复出现的根因。
    CONNECT_TIMEOUT_S = 20.0
    SUBSCRIBE_TIMEOUT_S = 10.0
    # 广播明明收得到、却连不上，连着失败这么多次就说明不是"设备不在"，而是本机
    # 蓝牙栈/适配器的状态坏了（BlueZ 里残留着旧连接是最常见的），重建扫描器让
    # 底层重新来过；再不行就按地址连，绕开可能已经陈旧的 BLEDevice 句柄。
    FAILS_BEFORE_RESCAN = 3
    FAILS_BEFORE_ADDRESS_MODE = 6
    # 一直收不到这个设备的广播也要管：设备断开后（比如狗出门遛了半小时），系统
    # 蓝牙栈有时还留着一条陈旧的连接/配对记录（Windows 的 WinRT 和 Linux 的
    # BlueZ 都会），于是根本不再上报它的广播，find() 永远返回 None，这个循环就
    # 静默地每秒空转下去，再也不会重连——这是另一条通往"再也连不上"的路。
    # 注意原有的扫描器看门狗管不了这种：另外几个设备和环境里的蓝牙设备一直在
    # 广播，"一条广播都收不到"的条件永远不成立。等超过这么久还没等到这个设备的
    # 广播，就重建扫描器让底层重新来过。
    WAIT_ADVERT_RESCAN_S = 120.0
    # 重建之后如果还是收不到，就别一直重建（每次重建都要动蓝牙栈），拉长到这个间隔
    WAIT_ADVERT_RESCAN_MAX_S = 600.0
    # 重建几次之后就把间隔拉长到半小时（ABSENT_RESCAN_MIN_INTERVAL_S）。
    #
    # ⚠ 这里**不是**"重建这么多次就再也不重建了"。原来是那样写的，而那正是
    #   "设备缺席一天再也连不上、只能重启命令"的成因：广播上不来的原因之一
    #   就是本机蓝牙栈的陈旧状态，而解开它的动作恰恰是重建。放弃之后
    #   「收不到广播」和「不再重建」互为因果，循环没有出口。
    #
    # 上面那条重建是为了治「设备在广播，但本机蓝牙栈留着陈旧的连接/配对记录，
    # 于是根本不上报它的广播」——重建一两次就该好。超过这么多次还收不到，
    # 多半是设备自己不在（没电、关机、丢了），那就降到半小时一次，别白白
    # 折腾蓝牙栈；但永远保留它自己回来的可能。
    #
    # 为什么这条重要：ALL_DEVICES=1 把当班和备用两组都挂上去，充电座上那几个
    # 本来就不广播。八个设备缺五个、每个各自每 10 分钟要求重建一次，就是通宵
    # 每两分钟动一次蓝牙栈——正好是 SharedScanner 当初要消灭的那种折腾，
    # 积累一夜足够把 WinRT 的蓝牙服务拖到假死，只能重启电脑。
    MAX_RESCANS_FOR_ABSENT = 3

    self_heal = _ble_self_heal_enabled()

    async def _wait_and_backoff(has_adv: bool = False):
        nonlocal backoff
        cap = min(MAX_BACKOFF, 30.0) if (self_heal and has_adv) else MAX_BACKOFF
        await asyncio.sleep(min(backoff, cap))
        backoff = min(backoff * 2, cap)

    is_mac = bool(_MAC_RE.match(device.ident))
    first_attempt = True
    fails = 0                       # 连续失败次数（连上一次就清零）
    waiting_since = time.monotonic()  # 从什么时候开始等这个设备的广播
    rescan_after = WAIT_ADVERT_RESCAN_S
    last_report = 0.0
    rescans_done = 0                # 为等这个设备的广播，已经要求重建过几次扫描器
    last_blind = time.monotonic()   # 上次盲连是什么时候（一开始不用马上盲连）
    while not stop_event.is_set():
        # 智能漫游调度：当前归属在别的采集机（如屋里已稳定连接），本机暂不抢连
        if roam is not None and not roam.should_connect(device.label):
            waiting_since = time.monotonic()
            await asyncio.sleep(1.0)
            continue
        # 纯内存查表，不发起任何蓝牙操作，找不到就等1秒再查，可以一直这样
        # 查下去，不管设备缺席多久都不会给蓝牙栈增加负担。
        ble_device = scanner.find(
            name_filter=None if is_mac else device.ident,
            address=device.ident if is_mac else None,
        )
        blind = False
        if ble_device is None:
            if first_attempt:
                print(f'[{device.label}] 等待 WitMotion 设备广播: {device.ident}...')
                first_attempt = False
            waited = time.monotonic() - waiting_since
            # 每 5 分钟报一次还在等，免得看日志以为程序卡死了
            if waited - last_report >= 300:
                last_report = waited
                print(f'[{device.label}] 仍未收到广播，已等待 {waited / 60:.0f} 分钟')
            # 缺席很久 + 别的设备照常在收数据：绝不动全局扫描器（避免折腾 WinRT 蓝牙栈）
            calm = rescans_done >= MAX_RESCANS_FOR_ABSENT and scanner.data_flowing()
            if waited >= (max(rescan_after, ABSENT_CALM_INTERVAL_S) if calm else rescan_after):
                if scanner.data_flowing():
                    waiting_since = time.monotonic()
                    last_report = 0.0
                else:
                    scanner_alive = (time.monotonic() - scanner.last_detect) < scanner.STALL_RESTART_S
                    await scanner.restart(f'{device.label} 已 {waited / 60:.0f} 分钟收不到广播')
                    rescans_done += 1
                    rescan_after = next_rescan_after(
                        rescan_after, rescans_done, scanner_alive,
                        MAX_RESCANS_FOR_ABSENT, WAIT_ADVERT_RESCAN_MAX_S)
                    waiting_since = time.monotonic()
                    last_report = 0.0

            # 隔一阵子直接按 MAC 盲连一次，不等广播。这是"重启命令就好了"里
            # 光靠重建扫描器复现不出来的那一半：陈旧的连接记录要靠新的 connect
            # 请求才会被清掉。设备真不在的话它会失败，等下一轮。
            mac = device.mac or (device.ident if is_mac else None)
            if should_blind_connect(time.monotonic() - last_blind, bool(mac),
                                    ABSENT_CALM_INTERVAL_S if calm else BLIND_CONNECT_INTERVAL_S):
                last_blind = time.monotonic()
                print(f'[{device.label}] 收不到广播已久，直接按 MAC 盲连一次: {mac}')
                ble_device = None
                blind = True
            else:
                await asyncio.sleep(1.0)
                continue

        # 找到广播了，等待计时重新开始（盲连那一路不重置：它并没有证明设备
        # 回来了，重置的话下一轮又要从 2 分钟慢慢退避上来）
        if not blind:
            # 缺席很久之后第一次重新收到广播：把失败计数也清零。
            #
            # 不清的话，缺席期间盲连攒下的几十次失败会让下面直接走"按 MAC 连"
            # 那条路（FAILS_BEFORE_ADDRESS_MODE=6），于是**跳过**用广播对象连、
            # 也跳过连上之后的名字核对（_warn_label_mismatch）——而刚收到的
            # 广播恰恰是最新鲜的句柄，正该用它。
            #
            # 只在"确实离开过一段时间"时清，不是每轮都清：广播一直收得到、
            # 只是连不上的那种情况必须让 fails 攒上去，否则永远到不了
            # FAILS_BEFORE_RESCAN / 按地址连这两级补救。
            if time.monotonic() - waiting_since > 60.0:
                fails = 0
            waiting_since = time.monotonic()
            rescan_after = WAIT_ADVERT_RESCAN_S
            rescans_done = 0
            last_report = 0.0

        disconnected = asyncio.Event()

        def on_disconnect(_client):
            disconnected.set()

        def _on_bat(pct, volts, raw):
            prev_v = getattr(device, 'battery_volts', None)
            device.battery_charging = bool(prev_v is not None and (volts - prev_v) >= 0.03)
            device.battery_pct = int(pct)
            device.battery_volts = float(volts)
            device.battery_ts = time.time()
        buf = StreamingByteBuffer(on_battery=_on_bat)
        # 连续失败多次之后改用"按地址连"：缓存的 BLEDevice 里带着底层句柄，设备
        # 离线很久再回来时那个句柄经常已经失效；传地址让 bleak 自己重新解析。
        # 盲连没有 BLEDevice 对象，只能按地址连
        if ble_device is None:
            target = device.mac or device.ident
        elif self_heal and fails >= FAILS_BEFORE_ADDRESS_MODE:
            # 奇偶交替：避免永久死锁在 MAC 字符串模式，轮流尝试新鲜广播句柄
            target = (device.mac or ble_device.address) if (fails % 2 == 1) else ble_device
        else:
            target = (device.mac or ble_device.address) if fails >= FAILS_BEFORE_ADDRESS_MODE else ble_device
        if self_heal and sys.platform == "win32":
            try:
                client = BleakClient(target, disconnected_callback=on_disconnect,
                                     winrt={"use_cached_services": False})
            except TypeError:
                client = BleakClient(target, disconnected_callback=on_disconnect)
        else:
            client = BleakClient(target, disconnected_callback=on_disconnect)
        timed_out = False
        try:
            # 串行排队握手（connect + start_notify）：防止多路并发握手把 Windows WinRT 蓝牙栈打死
            async with scanner.connect_lock:
                if stop_event.is_set() or (roam is not None and not roam.should_connect(device.label)):
                    continue
                await _wait_bounded(client.connect(), CONNECT_TIMEOUT_S)
                if ble_device is None:
                    print(f'[{device.label}] 盲连成功: {target}（这台设备其实在，'
                          f'只是广播没上报到本机——陈旧的蓝牙栈状态）')
                else:
                    print(f'[{device.label}] WitMotion 已连接: {ble_device.name}  {ble_device.address}')
                    _warn_label_mismatch(device, ble_device)
                    device.mac = ble_device.address
                waiting_since = time.monotonic()
                rescan_after = WAIT_ADVERT_RESCAN_S
                rescans_done = 0
                last_report = 0.0
                subscribed = None
                for uuid in DEFAULT_NOTIFY_CANDIDATES:
                    try:
                        await _wait_bounded(
                            client.start_notify(uuid, lambda s, d: on_data(s, d, buf)),
                            SUBSCRIBE_TIMEOUT_S,
                        )
                        subscribed = uuid
                        break
                    except Exception:
                        continue
                if subscribed is None:
                    print(f'[{device.label}] 订阅 Notify 失败，{backoff:.0f}秒后重试...')
                    raise RuntimeError('订阅失败')
                print(f'[{device.label}] 已订阅: {subscribed}')
                await asyncio.sleep(scanner.CONNECT_GAP_S)
            backoff = BASE_BACKOFF  # 连上了，重置退避
            fails = 0
            device.last_sample_ts = time.time()
            device.connected = True
            bat_poll_s = float(os.environ.get('BATTERY_POLL_SEC', '300') or '300')
            write_uuid = None
            if bat_poll_s > 0:
                try:
                    svcs = getattr(client, 'services', None)
                    if svcs is not None:
                        cand_set = {u.lower() for u in DEFAULT_WRITE_CANDIDATES}
                        for svc in svcs:
                            for ch in svc.characteristics:
                                props = set(getattr(ch, 'properties', []) or [])
                                if ch.uuid.lower() in cand_set and ('write' in props or 'write-without-response' in props):
                                    write_uuid = ch.uuid
                                    break
                            if write_uuid:
                                break
                except Exception:
                    write_uuid = None
            next_bat_ts = time.monotonic() + 2.0  # 连上 2 秒后先读一次，之后每 5 分钟静默读一次
            stale = False
            released = False
            while not stop_event.is_set() and not disconnected.is_set():
                await asyncio.sleep(0.1)
                if write_uuid and bat_poll_s > 0 and time.monotonic() >= next_bat_ts:
                    next_bat_ts = time.monotonic() + bat_poll_s
                    try:
                        await asyncio.wait_for(
                            client.write_gatt_char(write_uuid, CMD_READ_BATTERY, response=False),
                            timeout=2.0,
                        )
                    except Exception:
                        pass
                if roam is not None and roam.should_release(device.label):
                    released = True
                    break
                if time.time() - device.last_sample_ts > NO_DATA_TIMEOUT_S:
                    stale = True
                    break
            device.connected = False
            if released:
                owner = roam.owner_of(device.label) if roam is not None else ''
                print(f'[{device.label}] 漫游调度：交由 {owner or "其它采集机"} 接管，主动松手')
                continue
            if stale:
                print(f'[{device.label}] 连接未断但 {NO_DATA_TIMEOUT_S:.0f}s 没收到数据（假死），主动断开重连...')
                if ble_device is not None:
                    scanner.evict(ble_device.address)
                continue
            if disconnected.is_set():
                print(f'[{device.label}] 连接断开（信号问题），尝试自动重连...')
                continue
        except asyncio.TimeoutError:
            timed_out = True
            if stop_event.is_set():
                break
            device.connected = False
            fails += 1
            if ble_device is not None:
                scanner.evict(ble_device.address)
            print(f'[{device.label}] 连接/订阅超时（第 {fails} 次），{backoff:.0f}秒后重试...')
            if fails == FAILS_BEFORE_RESCAN and not scanner.data_flowing():
                await scanner.restart(f'{device.label} 广播收得到但连不上')
            await _wait_and_backoff(has_adv=not blind)
            continue
        except asyncio.CancelledError:
            timed_out = True
            if stop_event.is_set():
                break
            device.connected = False
            fails += 1
            if ble_device is not None:
                scanner.evict(ble_device.address)
            print(f'[{device.label}] WinRT 连接操作被底层取消（第 {fails} 次），{backoff:.0f}秒后重试...')
            if fails == FAILS_BEFORE_RESCAN and not scanner.data_flowing():
                await scanner.restart(f'{device.label} 广播收得到但连接被取消')
            await _wait_and_backoff(has_adv=not blind)
            continue
        except Exception as e:
            if stop_event.is_set():
                break
            device.connected = False
            fails += 1
            if ble_device is not None:
                scanner.evict(ble_device.address)
            print(f'[{device.label}] 连接异常: {e}（第 {fails} 次），{backoff:.0f}秒后重试...')
            if fails == FAILS_BEFORE_RESCAN and not scanner.data_flowing():
                await scanner.restart(f'{device.label} 广播收得到但连不上')
            await _wait_and_backoff(has_adv=not blind)
            continue
        finally:
            device.connected = False
            try:
                await _wait_bounded(client.disconnect(), 4.0)
            except BaseException:
                pass
            if self_heal:
                del client
                if fails > 0 and fails % 3 == 0:
                    gc.collect()
            if timed_out:
                # 给 WinRT 内核留 3 秒释放陈旧 GATT 句柄，避免句柄池打满导致蓝牙假死
                await asyncio.sleep(3.0)
        break
    print(f'[{device.label}] WitMotion 已断开')


async def run_hicc_device(device: ImuDevice, scan_timeout: float, reconnect_max_backoff: float = 300.0):
    """自动重连，原因同 run_wit_device（信号差导致真实断连，不重连就永远卡在断开状态）。"""
    from hicc_parse import (
        FrameBuffer, parse_dp_sequence, find_tx_uuid, find_rx_uuid, send_timesync, acc_raw_to_g,
        DP_ACC_X, DP_ACC_Y, DP_ACC_Z, DP_GYRO_X, DP_GYRO_Y, DP_GYRO_Z, CMD_REPORT,
    )

    if not _MAC_RE.match(device.ident):
        print(f'[{device.label}] HICC 设备必须用 MAC 地址指定，收到: {device.ident}')
        return

    address = device.ident
    device.mac = address

    def on_data(_, data: bytearray, fb):
        pc_ms = time.time() * 1000.0
        for frame in fb.feed(bytes(data)):
            if frame[3] != CMD_REPORT:
                continue
            dps = parse_dp_sequence(frame[6:-1])
            if DP_ACC_X not in dps or DP_GYRO_X not in dps:
                continue
            device.push({
                'pc_ms': pc_ms,
                'acc_x': acc_raw_to_g(dps[DP_ACC_X]), 'acc_y': acc_raw_to_g(dps[DP_ACC_Y]),
                'acc_z': acc_raw_to_g(dps[DP_ACC_Z]),
                'gyro_x': dps[DP_GYRO_X] / 1_000_000.0, 'gyro_y': dps[DP_GYRO_Y] / 1_000_000.0,
                'gyro_z': dps[DP_GYRO_Z] / 1_000_000.0,
            })

    # 指数退避，原因同 run_wit_device（长时间信号差时固定2秒重试，累计几千次
    # 连接尝试容易把Windows蓝牙栈拖垮，只能重启电脑才能恢复）。
    BASE_BACKOFF = 2.0
    MAX_BACKOFF = reconnect_max_backoff
    backoff = BASE_BACKOFF

    async def _wait_and_backoff():
        nonlocal backoff
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF)

    while not stop_event.is_set():
        print(f'[{device.label}] 连接 HICC: {address}')
        disconnected = asyncio.Event()

        def on_disconnect(_client):
            disconnected.set()

        fb = FrameBuffer()
        try:
            async with BleakClient(address, disconnected_callback=on_disconnect) as client:
                tx_uuid = await find_tx_uuid(client)
                rx_uuid = await find_rx_uuid(client)
                if tx_uuid is None:
                    print(f'[{device.label}] 找不到 HICC TX 特征值，{backoff:.0f}秒后重试...')
                    await _wait_and_backoff()
                    continue
                if rx_uuid:
                    await send_timesync(client, rx_uuid)
                await client.start_notify(tx_uuid, lambda s, d: on_data(s, d, fb))
                print(f'[{device.label}] 已订阅: {tx_uuid}')
                backoff = BASE_BACKOFF  # 连上了，重置退避
                while not stop_event.is_set() and not disconnected.is_set():
                    await asyncio.sleep(0.1)
                if disconnected.is_set():
                    print(f'[{device.label}] 连接断开（信号问题），尝试自动重连...')
                    continue
                try:
                    await client.stop_notify(tx_uuid)
                except Exception:
                    pass
        except Exception as e:
            if stop_event.is_set():
                break
            print(f'[{device.label}] 连接异常: {e}，{backoff:.0f}秒后重试...')
            await _wait_and_backoff()
            continue
        break
    print(f'[{device.label}] HICC 已断开')


def precheck_devices(devices: list[ImuDevice], scan_timeout: float = 12.0) -> list[str]:
    """
    开录前扫一次，确认设备真的在。返回**该拦下录制**的问题清单，空列表 = 可以开录。

    为什么值得单独扫一次：设备连不上时，重连循环会一直退避重试（这是对的，
    狗跑远了/项圈没电了要能自己恢复），但如果是**参数写错了**——名字打错、
    默认值还是出厂的 WT901BLE68、设备根本没开机——那就会安安静静录一整天，
    视频齐全而 IMU 的 CSV 一行数据都没有。这种样本导进平台就是"无 CSV 数据"，
    只能删掉重来，而那一天已经过去了。

    判据是**每只狗至少有一个设备在**，不是"每个设备都在"：
      - 一只狗少了一个（多半是备用那个在充电座上没电/丢了）→ 只警告，照常开录
      - 一只狗一个都不在 → 拦下来，它今晚会一行数据都没有
    按 display_name（--dog-name）分组；没给狗名时 display_name 就是 label，
    每个设备自成一组，规则自动退化成原来的"每个设备都要在"。

    hicc 设备按 MAC 直连、不走扫描，查不了，一律当"在"——查不了就不该拿它
    当缺席的证据去拦人。
    """
    wit = [d for d in devices if d.dev_type == 'wit']
    if not wit:
        return []

    async def _scan():
        seen = {}

        def _cb(dev, _adv):
            seen[dev.address.upper()] = (dev, time.monotonic())

        scanner = BleakScanner(detection_callback=_cb)
        await scanner.start()
        try:
            deadline = time.time() + scan_timeout
            while time.time() < deadline:
                await asyncio.sleep(0.5)
                # 全找齐了就不用把时间耗满
                if all(_resolve(d, list(seen.values()))[0] is not None for d in wit):
                    break
        finally:
            await scanner.stop()
        return list(seen.values())

    def _resolve(d, candidates):
        if _MAC_RE.match(d.ident):
            hit = [x for x, _ in candidates if x.address.upper() == d.ident.upper()]
            return (hit[0] if hit else None), None
        return match_by_name(d.ident, candidates)

    print(f'开录前预检：确认 {len(wit)} 个 IMU 设备都在（最多扫 {scan_timeout:.0f} 秒）...')

    # 必须放到独立线程里跑，不能用主线程。
    #
    # bleak 的 WinRT 后端要求所在线程是 MTA（多线程套间）。这个函数是在摄像头
    # 都打开之后才调用的，那时候 OpenCV 已经把主线程初始化成 GUI(STA) 了，
    # 直接在主线程 start() 扫描器会炸：
    #   BleakError: Thread is configured for Windows GUI but callbacks are not working.
    # 录制那条路（ble_thread_main）本来就是起一个新线程，从来没碰到这个问题；
    # 预检照做即可。新起的线程默认还没定套间，bleak 会自己按 MTA 初始化。
    box: dict = {}

    def _runner():
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            box['candidates'] = loop.run_until_complete(_scan())
        except Exception as e:  # noqa: BLE001 预检自己出错不该把录制拦下来
            box['error'] = e
        finally:
            loop.close()

    th = threading.Thread(target=_runner, daemon=True)
    th.start()
    # 扫描最多 scan_timeout，留一倍余量给启动/收尾；真卡住了也不能无限等
    th.join(timeout=scan_timeout * 2 + 15.0)
    if th.is_alive():
        print('  预检扫描没能在预期时间内结束，跳过预检直接开录（录起来之后设备照常自动重连）')
        return []
    if 'error' in box:
        # 预检是个保险，不是必经之路。它自己坏了就让开，别把能录的一天挡在门外
        print(f'  预检扫描出错，跳过预检直接开录（录起来之后设备照常自动重连）：{box["error"]}')
        return []
    candidates = box.get('candidates', [])

    missing: dict[str, str] = {}    # label -> 原因
    for d in wit:
        dev, err = _resolve(d, candidates)
        if err:
            missing[d.label] = err
        elif dev is None:
            missing[d.label] = '没扫到'
        else:
            # 只有按名字指定时才提醒"名字对不严实"。按 MAC 指定时 ident 是
            # MAC、dev.name 是设备名，永远不相等，拿来比就是每台设备都误报一句
            note = ''
            if not _MAC_RE.match(d.ident) and (dev.name or '').lower() != d.ident.lower():
                note = '  ← 名字不完全一致，确认是不是这个'
            print(f'  {d.label} = {dev.name}({dev.address}){note}')

    if not missing:
        return []

    # 按狗分组判断，不是逐个设备判断。
    #
    # ALL_DEVICES=1 会把当班和备用一起连，而备用那个正躺在充电座上——可能没电、
    # 可能干脆丢了（影棚的 WT7 历次扫描都没见过）。为这个拦住整晚录制是错的：
    # 那只狗身上的设备明明在，数据本来能录到。
    # 反过来，一只狗的设备一个都不在，它今晚就是一行数据都没有，这才该拦。
    #
    # 分组键是 display_name（--dog-name）。没给狗名时 display_name 就等于 label，
    # 每个设备自成一组，规则自动退化成"每个设备都要在"——跟原来的行为一致。
    #
    # hicc 设备不走扫描（按 MAC 直连），这里查不了，一律当"在"：查不了就不该
    # 拿它当缺席的证据去拦人。
    by_dog: dict[str, list] = {}
    for d in devices:
        by_dog.setdefault(d.display_name, []).append(d)

    blocking, warnings = [], []
    for dog, group in by_dog.items():
        gone = [d for d in group if d.label in missing]
        if not gone:
            continue
        detail = '、'.join(f'{d.label}({d.ident}) {missing[d.label]}' for d in gone)
        if len(gone) == len(group):
            blocking.append(f'{dog}：{detail}')
        else:
            alive = '、'.join(d.label for d in group if d.label not in missing)
            warnings.append(f'{detail} —— {dog} 还有 {alive} 在，继续录')

    if warnings:
        print('\n⚠ 这几个没扫到，但它们那只狗还有别的设备在，不拦：')
        for w in warnings:
            print(f'  {w}')
        print('  （备用设备在充电座上没电、或者已经丢了，都会是这个样子——值得抽空查一下）')

    if blocking:
        print('\n预检没过，这几只狗一个设备都没扫到，今晚会一行 IMU 数据都没有：')
        for p in blocking:
            print(f'  ✘ {p}')
        print('\n现场扫到的设备：')
        for dev, _ in sorted(candidates, key=lambda x: (x[0].name or '~')):
            print(f'  {(dev.name or "(无名称)"):<30s} {dev.address}')
    return blocking


def ble_thread_main(devices: list[ImuDevice], scan_timeout: float, reconnect_max_backoff: float = 300.0, cameras=None):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def run_all():
        # 整个录制过程只开一个常驻扫描器，所有 wit 设备共用（见 SharedScanner
        # 的说明）；hicc 设备是直接按 MAC 地址连接，不走扫描这条路，不受影响。
        scanner = SharedScanner()
        if devices:
            await scanner.start()
        roam = None
        try:
            from roam_client import RoamController
            roam = RoamController(devices, scanner=scanner if devices else None, cameras=cameras)
        except Exception as _e:
            print(f'[漫游调度] 加载失败（已忽略，继续本地独立模式）: {_e}')
        try:
            async def _supervise(lbl: str, make_coro):
                while not stop_event.is_set():
                    try:
                        await make_coro()
                        if stop_event.is_set():
                            return
                        print(f'[{lbl}] 采集协程意外退出，3秒后自动重新拉起...', flush=True)
                    except BaseException as exc:
                        if stop_event.is_set() or isinstance(exc, (KeyboardInterrupt, SystemExit)):
                            return
                        print(f'[{lbl}] 采集协程异常中断 ({type(exc).__name__}: {exc})，3秒后自动恢复...', flush=True)
                    await asyncio.sleep(3.0)

            labeled_tasks = []
            for d in devices:
                if d.dev_type == 'wit':
                    labeled_tasks.append((d.label, _supervise(d.label, lambda _d=d: run_wit_device(_d, scanner, reconnect_max_backoff, roam=roam))))
                else:
                    labeled_tasks.append((d.label, _supervise(d.label, lambda _d=d: run_hicc_device(_d, scan_timeout, reconnect_max_backoff))))
            # return_exceptions=True：某一个设备的协程如果出了没兜住的异常，
            # 只让那一个设备停止工作（后续一直显示 MISSING），不会连累其它设备/
            # 把整个录制程序都跟着终止——默认行为是只要有一个任务抛异常，
            # gather() 就直接把异常冒泡出去，把整个程序干掉。
            if any(d.dev_type == 'wit' for d in devices):
                labeled_tasks.append(('扫描器看门狗', scanner.watchdog(devices)))
            if roam is not None and roam.enabled:
                labeled_tasks.append(('漫游调度心跳', roam.run(stop_event)))
            results = await asyncio.gather(*(t for _, t in labeled_tasks), return_exceptions=True)
            for (label, _), result in zip(labeled_tasks, results):
                if isinstance(result, Exception):
                    print(f'[{label}] 协程异常退出（该设备后续会一直显示MISSING，其它设备不受影响）: {result}')
        finally:
            await scanner.stop()

    try:
        loop.run_until_complete(run_all())
    except Exception as e:
        print(f'BLE 线程异常: {e}')
    finally:
        stop_event.set()
        loop.close()


# ── 摄像头主循环 ──────────────────────────────────────────────────────────

def draw_overlay(frame, devices, elapsed, cam_fps, target_fps, frame_idx):
    h, w = frame.shape[:2]
    overlay = frame.copy()
    box_h = 30 + 26 * (len(devices) + 1)
    cv2.rectangle(overlay, (0, 0), (w, box_h), (0, 0, 0), -1)
    cv2.addWeighted(overlay, 0.45, frame, 0.55, 0, frame)

    def put(text, row, color=(200, 255, 200)):
        cv2.putText(frame, text, (12, 28 + row * 26),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 1, cv2.LINE_AA)

    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:23]
    put(f'{ts}  #{frame_idx}  t={elapsed:.1f}s  CAM {cam_fps:.1f}/{target_fps}fps', 0, (255, 255, 100))
    for i, (device, hz, lag_ms, missing) in enumerate(devices):
        if missing:
            color = (80, 80, 255)
            text = f'[{device.label}] MISSING'
        elif lag_ms < 50:
            color = (100, 255, 100)
            text = f'[{device.label}] {hz:.1f}Hz  lag={lag_ms:.0f}ms'
        elif lag_ms < 150:
            color = (50, 200, 255)
            text = f'[{device.label}] {hz:.1f}Hz  lag={lag_ms:.0f}ms'
        else:
            color = (80, 80, 255)
            text = f'[{device.label}] {hz:.1f}Hz  lag={lag_ms:.0f}ms !'
        put(text, i + 1, color)
    return frame


def run_camera(args, devices: list[ImuDevice]):
    target_fps = args.cam_fps

    cap = cv2.VideoCapture(args.camera)
    if not cap.isOpened():
        print(f'无法打开摄像头 {args.camera}')
        stop_event.set()
        return
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)
    cap.set(cv2.CAP_PROP_FPS, target_fps)
    actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    print(f'摄像头分辨率: {actual_w}x{actual_h}  目标帧率: {target_fps}fps')

    record_mode = args.duration and args.duration > 0
    loop_mode = args.loop and record_mode
    if args.loop and not record_mode:
        print('警告: --loop 需要配合 --duration 使用，已忽略 --loop。')

    if record_mode and args.warmup_sec > 0:
        print(f'预热 {args.warmup_sec:.1f}s...')
        until = time.time() + args.warmup_sec
        while time.time() < until and not stop_event.is_set():
            cap.read()
            time.sleep(1.0 / target_fps)
        print(f'预热结束: CAM {_measure_actual_fps(cap, warmup=0, sample=10):.1f}fps  '
              + '  '.join(f'{d.label}={d.current_hz():.1f}Hz' for d in devices))

    try:
        segment_no = 0
        while True:
            segment_no += 1
            if loop_mode:
                print(f'\n════ 第 {segment_no} 段录制开始 ════')
            should_stop = _run_one_segment(args, devices, cap, actual_w, actual_h, target_fps, record_mode)
            if not loop_mode or should_stop or stop_event.is_set():
                break
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        cap.release()
        try:
            cv2.destroyAllWindows()
        except cv2.error:
            pass


def _run_one_segment(args, devices: list[ImuDevice], cap, actual_w, actual_h, target_fps, record_mode) -> bool:
    """录制一段，返回是否应该整体停止（True=用户退出/出错，False=正常到时结束）。"""
    should_stop = [False]
    frame_interval = 1.0 / target_fps
    save_overlay = not args.no_save_overlay
    imu_sync = not args.no_imu_sync

    # 精确到毫秒，避免 --loop 循环录制时文件名撞车互相覆盖。
    ts_tag = datetime.now().strftime('%Y%m%d_%H%M%S%f')[:-3]
    os.makedirs(args.out_dir, exist_ok=True)
    base = os.path.join(args.out_dir, f'multi_{ts_tag}')

    video_writer = None
    csv_file = meta_file = None
    csv_writer = meta_writer = None

    csv_header = ['timestamp']
    meta_header = ['frame_idx', 'cam_timestamp', 'cam_fps']
    for d in devices:
        csv_header += [f'{d.label}_acc_x', f'{d.label}_acc_y', f'{d.label}_acc_z',
                        f'{d.label}_gyro_x', f'{d.label}_gyro_y', f'{d.label}_gyro_z']
        meta_header += [f'{d.label}_imu_timestamp', f'{d.label}_lag_ms', f'{d.label}_missing',
                         f'{d.label}_hz', f'{d.label}_acc_x', f'{d.label}_acc_y', f'{d.label}_acc_z',
                         f'{d.label}_gyro_x', f'{d.label}_gyro_y', f'{d.label}_gyro_z']

    if record_mode:
        video_path = f'{base}.mp4'
        use_ffmpeg = shutil.which('ffmpeg') is not None
        if use_ffmpeg:
            video_writer = _FfmpegVfrSink(video_path, actual_w, actual_h, crf=args.video_crf)
        else:
            fourcc = cv2.VideoWriter_fourcc(*'mp4v')
            video_writer = _Cv2CfrSink(video_path, fourcc, float(target_fps), actual_w, actual_h)
            print('警告: 未找到 ffmpeg，退化为固定 fps 写入视频。')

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
            d._raw_file = raw_file  # 挂在对象上方便统一关闭

        print(f'录制模式: {args.duration}s  视频→{video_path}')
        print(f'  组合CSV→{base}.csv  对齐信息→{base}_meta.csv')
        for d in devices:
            print(f'  {d.label} 原始流水→{base}_{d.label}_raw.csv')
    else:
        print('实时模式（按 Q 或 Ctrl+C 退出）。')

    start_time = time.time()
    next_tick = start_time
    frame_idx = 0
    elapsed = 0.0
    first_cam_ts_ms = None
    last_cam_ts_ms = None
    cam_ts_window: list[float] = []
    max_lag_ms = 3 * (1000.0 / target_fps)

    def cam_fps_tick(now):
        cutoff = now - 1.0
        while cam_ts_window and cam_ts_window[0] < cutoff:
            cam_ts_window.pop(0)
        cam_ts_window.append(now)
        return float(len(cam_ts_window))

    try:
        while not stop_event.is_set():
            if imu_sync:
                # 事件驱动：等任意一个设备来了新样本再抓帧，但等待时间不超过
                # 到下一个预定tick还剩多少（而不是固定的frame_interval*3）——
                # 否则IMU一直没有新样本送达时（比如断联、还没连上），每次都会
                # 傻等满这个固定超时，把实际fps拖到远低于目标fps。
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

            ret, frame = cap.read()
            if not ret:
                print('摄像头读取失败，退出。')
                should_stop[0] = True
                break

            cam_ts = time.time()
            cam_ts_ms = cam_ts * 1000.0
            frame_idx += 1
            elapsed = cam_ts - start_time
            if cam_ts < start_time:
                continue

            if first_cam_ts_ms is None:
                first_cam_ts_ms = cam_ts_ms
            last_cam_ts_ms = cam_ts_ms

            cam_fps = cam_fps_tick(cam_ts)
            cam_ts_str = datetime.fromtimestamp(cam_ts).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]

            csv_row = [cam_ts_str]
            meta_row = [frame_idx, cam_ts_str, f'{cam_fps:.1f}']
            overlay_info = []

            for d in devices:
                imu_row, lag_ms, missing = d.find_nearest(cam_ts_ms, max_lag_ms)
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
                overlay_info.append((d, hz, lag_ms, missing))

            if csv_writer:
                csv_writer.writerow(csv_row)
            if meta_writer:
                meta_writer.writerow(meta_row)

            display = draw_overlay(frame.copy(), overlay_info, elapsed, cam_fps, target_fps, frame_idx)
            if video_writer:
                video_writer.write(display if save_overlay else frame)

            try:
                cv2.imshow('IMU(multi) + Camera Sync', display)
            except cv2.error:
                if not record_mode:
                    print('cv2.imshow 不支持（可能是 headless 版本）。')
                    should_stop[0] = True
                    break

            if record_mode and elapsed >= args.duration:
                print(f'\n已达到录制时长 {args.duration}s，停止。')
                break

            try:
                key = cv2.waitKey(1) & 0xFF
            except cv2.error:
                key = 0xFF
            if key in (ord('q'), ord('Q'), 27):
                should_stop[0] = True
                break

    except KeyboardInterrupt:
        should_stop[0] = True
    finally:
        if stop_event.is_set():
            should_stop[0] = True
        if video_writer:
            video_writer.close()
        if csv_file:
            csv_file.close()
        if meta_file:
            meta_file.close()
        for d in devices:
            d.set_raw_writer(None)
            if hasattr(d, '_raw_file'):
                d._raw_file.close()
        print(f'\n共采集 {frame_idx} 帧视频  {elapsed:.1f}s')
        if record_mode:
            print(f'已保存: {base}.mp4  {base}.csv  {base}_meta.csv')
            for d in devices:
                print(f'       {base}_{d.label}_raw.csv')

            resampled_bases = {}
            if args.no_resample:
                # 不降采样，只把原始视频按每个设备复制一份、名字加上 _raw 后缀
                # （跟imu_camera_sync_multicam.py的 --no-resample 行为一致）：
                # {base}_{imu}_raw.mp4，直接复制 {base}.mp4。CSV 不用另外复制——
                # 原始IMU CSV本来就已经叫 {base}_{imu}_raw.csv，跟这里要配的
                # 文件名完全一样，复制自己会报错（SameFileError），跳过就行。
                # 单独的 {base}.mp4/{base}_imuN_raw.csv 原始文件也保留，两种都留，不删。
                print()
                print('── --no-resample：不降采样，原始视频按设备配对（原始文件也保留）──')
                for d in devices:
                    pair_video = f'{base}_{d.label}_raw.mp4'
                    try:
                        shutil.copyfile(f'{base}.mp4', pair_video)
                        print(f'       {pair_video} / {base}_{d.label}_raw.csv（视频复制自 {base}.mp4，'
                              f'跟 {d.label} 原始数据文件名一致，可直接拖拽配对）')
                    except OSError as e:
                        print(f'生成 {pair_video} 失败: {e}')
            else:
                for d in devices:
                    resampled_base = f'{base}_{d.label}_resampled{args.resample_hz:g}hz'
                    resample_raw_imu(
                        f'{base}_{d.label}_raw.csv', f'{resampled_base}.csv', args.resample_hz,
                        t_start_ms=first_cam_ts_ms, t_end_ms=last_cam_ts_ms,
                    )
                    print(f'       {resampled_base}.csv（{d.label} 降采样，起止时间已对齐视频）')
                    try:
                        shutil.copyfile(f'{base}.mp4', f'{resampled_base}.mp4')
                        print(f'       {resampled_base}.mp4（复制，供 Label Studio 与 {d.label} resampled CSV 配对）')
                    except OSError as e:
                        print(f'复制 {d.label} 配对视频失败: {e}')
                    resampled_bases[d.label] = resampled_base

            print()
            print('── 自动对齐校验（组合CSV，按帧对齐）──')
            try:
                import check_alignment
                check_alignment.run_check(base)
            except Exception as e:
                print(f'对齐校验运行失败: {e}（可手动运行 python check_alignment.py {base}）')

            for label, resampled_base in resampled_bases.items():
                print()
                print(f'── 自动对齐校验（{label} 降采样版）──')
                try:
                    import check_alignment
                    check_alignment.run_check(resampled_base, meta_base=base, strict_frame_match=False)
                except Exception as e:
                    print(f'对齐校验运行失败: {e}（可手动运行 python check_alignment.py {resampled_base}）')

            if args.resample_only:
                for p in [f'{base}.mp4', f'{base}.csv', f'{base}_meta.csv']:
                    try:
                        os.remove(p)
                    except OSError as e:
                        print(f'删除 {p} 失败: {e}')
                for d in devices:
                    try:
                        os.remove(f'{base}_{d.label}_raw.csv')
                    except OSError as e:
                        print(f'删除 {base}_{d.label}_raw.csv 失败: {e}')
                print(f'\n--resample-only: 已删除原始文件，只保留各设备的 resampled mp4/csv')

    return should_stop[0]


def run_probe(args, devices: list[ImuDevice], probe_seconds: float = 5.0):
    """探测摄像头能力 + 短暂连接所有 IMU 设备测量各自实际输出频率，不录制。"""
    probe_camera(args.camera)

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


def parse_imu_spec(spec: str) -> tuple[str, str]:
    if '=' not in spec:
        raise ValueError(f'--imu 格式应为 类型=标识，例如 wit=WTSDCL 或 hicc=EA:CB:3E:CF:00:1A，收到: {spec!r}')
    dev_type, ident = spec.split('=', 1)
    dev_type = dev_type.strip().lower()
    if dev_type not in ('wit', 'hicc'):
        raise ValueError(f'--imu 类型只能是 wit 或 hicc，收到: {dev_type!r}')
    return dev_type, ident.strip()


def main():
    ap = argparse.ArgumentParser(description='一个摄像头 + 多个 IMU 设备同步采集')
    ap.add_argument('--imu', action='append', required=True,
                    help='IMU 设备，格式 类型=标识，可重复传多个。例如 --imu wit=WTSDCL --imu hicc=EA:CB:3E:CF:00:1A。'
                         'wit 的标识可以是名称关键字或 MAC 地址（自动识别）；hicc 必须用 MAC 地址。')
    ap.add_argument('--camera', type=int, default=0, help='摄像头编号，默认 0')
    ap.add_argument('--width', type=int, default=1280, help='摄像头请求分辨率宽，默认 1280（720p）')
    ap.add_argument('--height', type=int, default=720, help='摄像头请求分辨率高，默认 720（720p）')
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
    ap.add_argument('--no-save-overlay', action='store_true',
                    help='保存干净视频（不含叠加信息）；默认保存带叠加信息的视频')
    ap.add_argument('--no-imu-sync', action='store_true',
                    help='关闭事件驱动同步，改用固定定时器抓帧')
    ap.add_argument('--resample-hz', type=float, default=25.0,
                    help='录制结束后把每个设备的原始IMU流水降采样到该频率，默认25Hz')
    ap.add_argument('--resample-only', action='store_true',
                    help='只保留各设备的降采样版文件，删除原始的 {base}.mp4/.csv/_meta.csv/_raw.csv')
    ap.add_argument('--no-resample', action='store_true',
                    help='跟 --resample-only 相反：完全跳过降采样这一步，不生成任何 '
                         '{base}_imuN_resampled{HZ}hz.mp4/.csv 文件，只按设备把原始视频/CSV配对成 '
                         '{base}_imuN_raw.mp4/.csv（同时保留单独的 {base}.mp4/{base}_imuN_raw.csv）。'
                         '跟 --resample-only 互斥。')
    ap.add_argument('--loop', action='store_true',
                    help='循环录制模式：每段 --duration 秒，录完自动开始下一段，直到按 Q/ESC 或 Ctrl+C 才停止')
    ap.add_argument('--probe', action='store_true',
                    help='只探测硬件能力（摄像头 + 各IMU设备当前实际输出频率），不录制，探测完直接退出')
    args = ap.parse_args()

    # 日志留存：终端照常打印，同时逐行带时间戳写进 logs/。录制是连着好几天跑的，
    # BLE 断连这类问题必须能回头翻几小时前发生了什么（见 log_setup.py）
    log_path = log_setup.setup(prefix='record_multi')
    print(f'[日志] 本次输出同时写入: {log_path}')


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
        devices.append(ImuDevice(dev_type, ident, label=f'imu{i}'))

    if args.probe:
        run_probe(args, devices)
        return

    t = threading.Thread(target=ble_thread_main,
                         args=(devices, args.scan_timeout, args.reconnect_max_backoff), daemon=True)
    t.start()

    print('等待 BLE 连接中...')
    time.sleep(2.0)

    run_camera(args, devices)

    stop_event.set()
    t.join(timeout=3.0)


if __name__ == '__main__':
    main()
