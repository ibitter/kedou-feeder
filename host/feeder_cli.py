"""feeder_cli.py - 飞达命令行工具（真机 / 模拟器双模式）

示例：
    # 没有硬件，先用模拟器熟悉命令
    python host/feeder_cli.py --sim scan
    python host/feeder_cli.py --sim --addr 0x05 init
    python host/feeder_cli.py --sim --addr 0x05 feed --mm 4
    python host/feeder_cli.py --sim --addr 0x05 status

    # 真机：USB-RS485 适配器接到飞达总线上（注意 A/B 极性与终端电阻）
    python host/feeder_cli.py --port COM7 scan
    python host/feeder_cli.py --port COM7 --addr 0x05 feed --mm 4 --wait

    # 没有 USB-RS485 适配器：经 LumenPnP 主板 G-code 桥接
    python host/feeder_cli.py --port COM3 --m485 version

真机模式依赖 pyserial：pip install pyserial
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import photon_protocol as pp

DEFAULT_TIMEOUT = 0.12
DEBUG = False                       # --debug：打印桥/串口原始收发


# ---------------------------------------------------------------- 传输层
class SimTransport:
    """进程内模拟器：一台飞达挂在"总线"上。"""

    def __init__(self, uuid: bytes | None = None, address: int = 0x00,
                 initialized: bool = False):
        from feeder_sim import FeederParams, FeederSim
        params = FeederParams(address=address)
        self.feeder = FeederSim(uuid=uuid, params=params)
        # --sim-init：把模拟飞达直接置为"已编址且已初始化"，
        # 便于单条命令演示 feed / trim / status（它们要求先 init）
        if initialized:
            self.feeder.initialized = True

    def transact(self, pkt: pp.Packet, timeout: float = DEFAULT_TIMEOUT) -> list[pp.Packet]:
        if timeout < 0.008:
            time.sleep(timeout)
        return self.feeder.handle(pkt)

    def close(self) -> None:
        pass


class SerialTransport:
    """真实 RS485 总线（半双工，依赖 USB-RS485 适配器的自动收发）。"""

    def __init__(self, port: str, baud: int = 57600):
        try:
            import serial                                       # noqa: F401
        except ImportError as exc:                                # pragma: no cover
            raise SystemExit("缺少 pyserial：pip install pyserial") from exc
        import serial
        try:
            self.ser = serial.Serial(port, baud, bytesize=8, parity="N", stopbits=1,
                                     timeout=0.002, write_timeout=0.2)
        except serial.SerialException as exc:
            raise SystemExit(f"无法打开 {port}：{exc}\n请先关闭占用该串口的程序（如 OpenPnP）") from exc

    def _read_frame(self, deadline: float) -> pp.Packet | None:
        buf = bytearray()
        while time.time() < deadline:
            b = self.ser.read(1)
            if not b:
                continue
            buf.append(b[0])
            # 按 buf[3] 的载荷长度切帧；长度不匹配就逐字节滑动重同步，
            # 避免开头混入杂波时一直等一个永远凑不齐的长帧。
            while len(buf) >= 5:
                total = 5 + buf[3]
                if len(buf) < total:
                    break
                if len(buf) > total:
                    buf = buf[1:]
                    continue
                pkt = pp.Packet.decode(bytes(buf))
                if pkt:
                    return pkt
                buf = buf[1:]
        return None

    def monitor(self, seconds: float) -> int:
        """只收不发：按时间分组打印总线上的原始字节，用于判断发送侧真实输出。"""
        print(f"监听 {seconds:.1f}s（57600 8N1，只收不发）...")
        t0 = time.time()
        events = []
        while time.time() - t0 < seconds:
            b = self.ser.read(1)
            if b:
                events.append((time.time() - t0, b[0]))

        if not events:
            print("  收到 0 字节：总线上没有任何数据")
            print("  → 发送侧没驱动总线（DE/P3.5、MAX3078E、A-B 方向、适配器方向控制）")
            return 1

        # 间隔 >20ms 视为新的一组，用于区分“周期性心跳”与“开串口瞬间的杂波”
        groups = []
        for ts, v in events:
            if groups and (ts - groups[-1][-1][0]) < 0.02:
                groups[-1].append((ts, v))
            else:
                groups.append([(ts, v)])

        print(f"  共 {len(events)} 字节，{len(groups)} 组：")
        for g in groups:
            data = bytes(v for _, v in g).hex(" ").upper()
            print(f"  [{g[0][0]:7.3f}s] {len(g):2d}B  {data}")
        return 0

    def transact(self, pkt: pp.Packet, timeout: float = DEFAULT_TIMEOUT) -> list[pp.Packet]:
        self.ser.reset_input_buffer()
        self.ser.write(pkt.encode())
        out = []
        deadline = time.time() + timeout
        while True:
            r = self._read_frame(deadline)
            if r is None:
                break
            if r.frm == pp.CONTROLLER or r.packet_id != pkt.packet_id:
                continue
            out.append(r)
        return out

    def close(self) -> None:
        self.ser.close()


class M485Transport:
    """经贴片机主板桥接：发送 G-code `M485 <hex>`，解析 `rs485-reply: <hex>`。

    适用于没有 USB-RS485 适配器、只有主板 USB 串口的情况（CH340/CDC）。
    主板负责半双工方向控制，主机侧不需要 DE。
    """

    def __init__(self, port: str, baud: int = 115200, timeout: float = 0.5):
        try:
            import serial                                       # noqa: F401
        except ImportError as exc:                                # pragma: no cover
            raise SystemExit("缺少 pyserial：pip install pyserial") from exc
        import serial
        try:
            self.ser = serial.Serial(port, baud, bytesize=8, parity="N", stopbits=1,
                                     timeout=0.02, write_timeout=0.5)
        except serial.SerialException as exc:
            raise SystemExit(f"无法打开 {port}：{exc}\n请先关闭占用该串口的程序（如 OpenPnP）") from exc
        self.timeout = timeout

    def transact(self, pkt: pp.Packet, timeout: float = DEFAULT_TIMEOUT) -> list[pp.Packet]:
        timeout = max(timeout, self.timeout)
        cmd = b"M485 " + pkt.encode().hex().upper().encode("ascii") + b"\n"
        if DEBUG:
            print(f"  [tx] {cmd.decode('ascii').strip()}")
        self.ser.reset_input_buffer()
        self.ser.write(cmd)
        self.ser.flush()

        deadline = time.time() + timeout
        while time.time() < deadline:
            line = self.ser.readline().decode("ascii", errors="replace").strip()
            if DEBUG and line:
                print(f"  [rx] {line}")
            if not line or "rs485-reply:" not in line:
                continue
            raw_hex = line.split("rs485-reply:", 1)[1].strip()
            try:
                raw = bytes.fromhex(raw_hex)
            except ValueError:
                continue
            r = pp.Packet.decode(raw)
            if r is None or r.frm == pp.CONTROLLER:
                continue
            if r.packet_id != pkt.packet_id:
                continue                # 上一条命令的残留回复：跳过，继续等本帧
            return [r]
        return []

    def close(self) -> None:
        self.ser.close()


# ---------------------------------------------------------------- 命令实现
def _uuid_text(u: bytes) -> str:
    return "-".join(f"{b:02X}" for b in u)


def _print_response(rsp: list[pp.Packet], show_payload: bool = True) -> bool:
    if not rsp:
        print("  <无应答>")
        return False
    for p in rsp:
        status = pp.STATUS_OK if p.payload[0] == 0 else p.payload[0]
        extra = ""
        if p.payload[0] == 0 and len(p.payload) >= 13:
            extra = f" uuid={_uuid_text(p.payload[1:13])}"
        print(f"  from=0x{p.frm:02X} pid=0x{p.packet_id:02X} status=0x{p.status:02X} "
              f"payload={p.payload.hex().upper()}{extra}")
        del status
    return all(p.payload[0] == pp.STATUS_OK for p in rsp)


def cmd_scan(t: SimTransport | SerialTransport, args) -> int:
    """0xC3 广播扫描未编址飞达；--program 时顺带按顺序编址。"""
    print(f"扫描 {args.seconds:.1f}s（发 0xC3 广播）...")
    seen: dict[bytes, int] = {}
    deadline = time.time() + args.seconds
    pid = 0x40
    while time.time() < deadline:
        for p in t.transact(pp.uninitialized_feeders_respond(pid), timeout=DEFAULT_TIMEOUT):
            if len(p.payload) >= 13:
                seen.setdefault(p.payload[1:13], p.frm)
        pid = (pid + 1) & 0xFF

    if not seen:
        print("未发现未编址飞达（可能已编址，或 A/B 接反 / 无终端电阻）")
    for i, (uuid, frm) in enumerate(seen.items()):
        print(f"  第 {i + 1} 台 uuid={_uuid_text(uuid)} from=0x{frm:02X}")

    if seen and args.program is not None:
        for i, uuid in enumerate(seen):
            slot = args.program + i
            r = t.transact(pp.program_feeder_floor(uuid, slot, 0x50 + i))
            ok = _print_response(r)
            print(f"  {'编址成功' if ok else '编址失败'} uuid={_uuid_text(uuid)} → 槽位 0x{slot:02X}")
    return 0 if seen else 1


def cmd_init(t, args) -> int:
    """先 0x01 取 UUID，再 0x02 绑定（每次上电都要做）。"""
    r = t.transact(pp.get_feeder_id(args.addr, 0x60))
    if not r or len(r[0].payload) < 13:
        print("读 UUID 失败")
        return 1
    uuid = r[0].payload[1:13]
    print(f"uuid={_uuid_text(uuid)}")
    r = t.transact(pp.initialize_feeder(args.addr, 0x61, uuid))
    _print_response(r)
    return 0 if r and r[0].payload[0] == pp.STATUS_OK else 1


def _mm_to_tenths(mm: float) -> int:
    tenths = int(round(mm * 10))
    if abs(mm * 10.0 - round(mm * 10.0)) > 1e-6:
        raise SystemExit(f"步距必须是 0.1mm 的整数倍（当前 {mm}mm）")
    if not 1 <= tenths <= 255:
        raise SystemExit(f"送料距离必须在 0.1~25.5mm（当前 {mm}mm）")
    return tenths


def _require_unicast(addr: int, cmd: str) -> int | None:
    """写类命令禁止广播：广播会让总线上所有飞达同时动作/写 EEPROM。"""
    if addr == pp.BROADCAST:
        print(f"{cmd} 不能用广播地址 0xFF，请用 --addr 指定目标槽位")
        return 2
    return None


def cmd_feed(t, args, forward: bool) -> int:
    err = _require_unicast(args.addr, "feed" if forward else "back")
    if err is not None:
        return err
    tenths = _mm_to_tenths(args.mm)
    builder = pp.move_feed_forward if forward else pp.move_feed_backward
    r = t.transact(builder(args.addr, 0x70, tenths))
    if not r:
        print("无应答（未初始化？地址错？）")
        return 1
    eta = (r[0].payload[1] << 8 | r[0].payload[2]) if len(r[0].payload) >= 3 else 0
    print(f"status=0x{r[0].payload[0]:02X} eta={eta}ms")
    if not args.wait or r[0].payload[0] != pp.STATUS_OK:
        return 0

    # 与 OpenPnP 一致：运动期间不响应，等 ETA 后按 50ms 轮询 0x06
    time.sleep(eta / 1000.0)
    deadline = time.time() + 3 * eta / 1000.0
    pid = 0x71
    while time.time() < deadline:
        r = t.transact(pp.move_feed_status(args.addr, pid), timeout=0.05)
        pid = (pid + 1) & 0xFF
        if r:
            st = r[0].payload[0]
            print(f"最终结果 status=0x{st:02X} ({'OK' if st == 0 else 'COULDNT_REACH'})")
            return 0 if st == pp.STATUS_OK else 2
        time.sleep(0.05)
    print("轮询超时")
    return 1


def cmd_status(t, args) -> int:
    r = t.transact(pp.move_feed_status(args.addr, 0x72))
    if not r:
        return 1
    st = r[0].payload[0]
    print(f"最近送料结果 status=0x{st:02X} ({'OK' if st == 0 else 'COULDNT_REACH'})")
    return 0


def cmd_identify(t, args) -> int:
    uuid = bytes.fromhex(args.uuid.replace("-", ""))
    r = t.transact(pp.identify_feeder(uuid, 0x73), timeout=0.3)
    _print_response(r)
    return 0 if r else 1


def cmd_version(t, args) -> int:
    # 主板桥转发偶尔延迟较大：5s 内用递增 packetId 连续重发
    deadline = time.time() + 5.0
    pid = 0x60
    while time.time() < deadline:
        r = t.transact(pp.get_version(args.addr, pid), timeout=0.4)
        if r and len(r[0].payload) >= 2:
            print(f"协议版本={r[0].payload[1]}")
            return 0
        pid = (pid + 1) & 0xFF
    print("无应答")
    return 1


def cmd_diag(t, args) -> int:
    r = t.transact(pp.vendor_options(args.addr, 0x75, bytes([0x04])))
    if not r or len(r[0].payload) < 1 + 20:
        print("无应答")
        return 1
    b = r[0].payload[1:]
    print(f"  协议版本   : {b[1]}")
    print(f"  最近送料   : 0x{b[2]:02X}")
    print(f"  剥膜光电   : {'遮挡' if b[3] else '透光'}")
    print(f"  料带在位   : {'是' if b[4] else '否'}")
    print(f"  运行秒数   : {(b[5] << 8) | b[6]}")
    print(f"  功能 flags : 0x{b[7]:02X}  (bit0 剥膜自检)")
    return 0


def cmd_cal(t, args) -> int:
    extra = bytes([args.ticks >> 8, args.ticks & 0xFF]) if args.ticks is not None else b""
    r = t.transact(pp.vendor_options(args.addr, 0x76, bytes([0x03]) + extra))
    if not r or len(r[0].payload) < 1 + 20:
        print("无应答")
        return 1
    b = r[0].payload[1:]
    if b[1] == 0xFF:
        print("参数越界（允许 50..2000）")
        return 2
    print(f"ticks_per_mm = {(b[1] << 8) | b[2]}")
    return 0


def cmd_flags(t, args) -> int:
    if args.peel_check is None:
        # 只读：复用 0x04 诊断帧里的 flags 字段
        r = t.transact(pp.vendor_options(args.addr, 0x77, bytes([0x04])))
        if not r or len(r[0].payload) < 1 + 20:
            print("无应答")
            return 1
        flags = r[0].payload[1:][7]
        print(f"flags = 0x{flags:02X}（剥膜自检 {'开' if flags & 0x01 else '关'}）")
        return 0

    err = _require_unicast(args.addr, "flags")
    if err is not None:
        return err
    if not args.yes:
        print(f"将写入 flags 剥膜自检={'开' if args.peel_check else '关'}，请加 --yes 确认")
        return 2
    val = 0x01 if args.peel_check else 0x00
    r = t.transact(pp.vendor_options(args.addr, 0x77, bytes([0x05, val])))
    if not r or len(r[0].payload) < 1 + 20:
        print("无应答")
        return 1
    print(f"flags = 0x{r[0].payload[2]:02X}")
    return 0


def cmd_counters(t, args) -> int:
    r = t.transact(pp.vendor_read_counters(args.addr, 0x7A))
    if not r or len(r[0].payload) < 1 + 20:
        print("无应答")
        return 1
    b = r[0].payload[1:]
    stall = b[1] | (b[2] << 8)
    count = b[3] | (b[4] << 8) | (b[5] << 16) | (b[6] << 24)
    print(f"  送料次数 : {count}")
    print(f"  堵转计数 : {stall}")
    return 0


def cmd_reset_counters(t, args) -> int:
    err = _require_unicast(args.addr, "reset-count")
    if err is not None:
        return err
    if not args.yes:
        print("计数清零不可恢复，请加 --yes 确认")
        return 2
    r = t.transact(pp.vendor_reset_counters(args.addr, 0x7B))
    if not r or len(r[0].payload) < 1 + 20:
        print("无应答")
        return 1
    if r[0].payload[2] != 0:
        print(f"存储失败（0x{r[0].payload[2]:02X}）")
        return 1
    print("送料计数已清零")
    return 0


def cmd_trim(t, args) -> int:
    if args.deg is None and not args.default:
        r = t.transact(pp.vendor_get_feed_trim(args.addr, 0x7C))
        if not r or len(r[0].payload) < 1 + 20:
            print("无应答")
            return 1
        b = r[0].payload[1:]
        span = (b[1] << 8) | b[2]
        dflt = (b[3] << 8) | b[4]
        print(f"  2mm 半行程: {pp.span_us_to_deg(span)}°（{span} µs，默认 "
              f"{pp.span_us_to_deg(dflt)}°，范围 "
              f"{pp.SPAN_DEG_MIN}~{pp.SPAN_DEG_MAX}°）")
        return 0

    deg = 0 if args.default else args.deg
    if deg != 0 and not pp.SPAN_DEG_MIN <= deg <= pp.SPAN_DEG_MAX:
        print(f"角度越界（{pp.SPAN_DEG_MIN}~{pp.SPAN_DEG_MAX}°）")
        return 2
    err = _require_unicast(args.addr, "trim")
    if err is not None:
        return err
    if not args.yes:
        print(f"将写入 2mm 校正 {deg if deg else f'默认 {pp.SPAN_DEG_DEFAULT}'}°，"
              "请加 --yes 确认")
        return 2
    span = 0 if deg == 0 else pp.deg_to_span_us(deg)
    r = t.transact(pp.vendor_set_feed_trim(args.addr, span, 0x7D))
    if not r or len(r[0].payload) < 1 + 20:
        print("无应答")
        return 1
    code = r[0].payload[2]
    if code == 0x01:
        print("参数越界（72~108°）")
        return 2
    if code != 0x00:
        print(f"存储失败（0x{code:02X}）")
        return 1
    cur = (r[0].payload[3] << 8) | r[0].payload[4]
    print(f"2mm 半行程已写入：{pp.span_us_to_deg(cur)}°（{cur} µs）")
    return 0


def cmd_address(t, args) -> int:
    uuid = bytes.fromhex(args.uuid.replace("-", ""))
    r = t.transact(pp.get_feeder_address(uuid, 0x78), timeout=0.3)
    if r:
        print(f"槽位地址 = 0x{r[0].frm:02X}")
        return 0
    print("无应答")
    return 1


def cmd_program(t, args) -> int:
    uuid = bytes.fromhex(args.uuid.replace("-", ""))
    r = t.transact(pp.program_feeder_floor(uuid, args.slot, 0x79), timeout=0.3)
    _print_response(r)
    return 0 if r and r[0].payload[0] == 0 else 1


def cmd_monitor(t, args) -> int:
    mon = getattr(t, "monitor", None)
    if mon is None:
        print("当前模式（模拟器 / M485 桥接）不支持 monitor")
        return 2
    return mon(args.seconds)


def cmd_raw(t, args) -> int:
    raw = bytes.fromhex(args.hex.replace(" ", ""))
    pkt = pp.Packet.decode(raw)
    if pkt is None:
        print("帧格式/CRC 无效")
        return 2
    _print_response(t.transact(pkt))
    return 0


def cmd_selftest(t, args) -> int:
    """验证固件专用（0x1F）：确认 EEPROM=64K 后能否擦写指定逻辑地址。"""
    r = t.transact(pp.iap_selftest(args.addr, 0x7A, args.at, args.no_erase), timeout=0.5)
    if not r:
        print("无应答（未烧验证固件 / 地址不对 / 飞达未编址请用 --addr 255）")
        return 1
    p = r[0].payload
    if len(p) < 7:
        print(f"应答过短：{p.hex(' ').upper()}")
        return 1
    err, cf, rb = p[1], p[2], p[3:7]
    print(f"地址 0x{args.at:04X}   扇区 0x{args.at & 0xFE00:04X}")
    print(f"  模式     : {'只读' if args.no_erase else '擦除 + 写入 + 回读'}")
    print(f"  回读字节 : {rb.hex(' ').upper()}")
    print(f"  CMD_FAIL : {'是' if cf else '否'}")
    if err:
        print("  结果     : 失败，回读值与写入值不一致")
        print("  → 该地址不可擦写：检查 STC-ISP 的 EEPROM 大小是否已设为 64K")
        return 2
    if args.no_erase:
        print("  结果     : 只读完成（未擦写）")
        return 0
    print("  结果     : 通过，该地址可被用户代码擦写")
    return 0


def cmd_enter_isp(t, args) -> int:
    """临时工装（0x2E）：让飞达经用户 ISP 重启一次，验证 ISP 可执行并能跳回。

    等待期间刻意不发任何命令：飞达重启时多余的帧会让主板 M485 桥卡在异常
    状态，导致后续命令都收不到回复（飞达本身其实正常）。
    """
    print("发送 0x2E：飞达进入用户 ISP ...")
    # 主板桥对重复 pid/相同帧转发不稳定，这里用递增 pid 重发（0x2E 幂等）
    r = None
    for pid in (0x7B, 0x7C, 0x7D, 0x7E):
        r = t.transact(pp.enter_isp(args.addr, pid), timeout=0.5)
        if r:
            break
    if not r:
        print("无应答（未烧 feeder_image.hex / 地址不对 / 主循环忙）")
        return 1
    if r[0].status != pp.STATUS_OK:
        print("飞达拒绝：用户 ISP 入口没有 LJMP，请烧合并镜像 feeder_image.hex")
        return 2
    print("已应答；静默等待 4s（ISP 校验 + 跳回应用）...")
    time.sleep(4.0)
    deadline = time.time() + 8.0
    pid = 0x60
    while time.time() < deadline:
        v = t.transact(pp.get_version(args.addr, pid), timeout=0.5)
        if v:
            print(f"跳回应用正常：status=0x{v[0].status:02X} "
                  f"payload={v[0].payload.hex().upper()}")
            return 0
        pid = (pid + 1) & 0xFF
    print("跳回后无应答。若 LED 是慢闪（亮200ms/灭800ms），说明应用已在运行：")
    print("  请给主板/M485 桥断电重上电（只重启飞达无效），再单独跑 version。")
    return 2


def _tx_retry(t, make_pkt, pid: int, tries: int = 3, timeout: float = 0.6):
    """发一条升级命令；无应答时换 packetId 重试。

    返回 (packet|None, next_pid)。只有 STATUS_OK 视为成功，其它状态立即返回 None。
    """
    for _ in range(tries):
        r = t.transact(make_pkt(pid), timeout=timeout)
        pid = (pid + 1) & 0xFF
        if r:
            return (r[0] if r[0].status == pp.STATUS_OK else None), pid
    return None, pid


def load_upgrade_image(path: str):
    """解析合并镜像的 0xFE00 启动信息，返回 (长度, CRC32, 入口 3B, 应用数据)。"""
    tools = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    import make_image

    mem = make_image.read_hex(path)
    base = make_image.BOOT_INFO_BASE
    hdr = bytes(mem.get(base + i, 0xFF) for i in range(make_image.BOOT_INFO_SIZE))
    if hdr[0] != make_image.MAGIC0 or hdr[1] != make_image.MAGIC1:
        raise ValueError("镜像 0xFE00 没有启动信息：请用 build.ps1 生成的 feeder_image.hex")
    entry = hdr[2:5]
    length = (hdr[5] << 8) | hdr[6]
    crc = int.from_bytes(hdr[7:11], "big")
    if entry[0] != make_image.LJMP_OPCODE:
        raise ValueError(f"启动信息入口无效：{entry.hex(' ').upper()}")
    if length < make_image.APP_MIN_LEN or length > make_image.APP_MAX_END + 1:
        raise ValueError(f"启动信息长度非法：{length}")
    data = bytes(mem.get(i, 0xFF) for i in range(length))
    if data[0] != make_image.LJMP_OPCODE:
        raise ValueError("镜像 0x0000 不是 LJMP（生成镜像时漏了 --patch-reset？）")
    return length, crc, entry, data


def do_upgrade(t, addr: int, length: int, crc: int, entry: bytes, data: bytes,
               uuid: bytes | None = None, log=print, progress=None) -> bool:
    """对一台飞达执行完整的 0x30–0x33 在线升级（阻塞）。成功返回 True。

    uuid 非空时 0x30 按 UUID 匹配（addr 可为广播 0xFF，用于未编址飞达）；
    数据阶段仍发往 addr。CLI 与 GUI（批量升级）共用本函数。
    """
    tag = f"[0x{addr:02X}]"
    pid = 0x80

    # 1) 0x30 进入用户 ISP（应用侧先作废启动信息，再跳 ISP 入口）
    log(f"{tag} 0x30 进入用户 ISP ...")
    r, pid = _tx_retry(t, lambda p: pp.upgrade_enter(addr, p, uuid), pid)
    if r is None:
        log(f"{tag} 进入失败：确认已烧 feeder_image.hex、地址正确（请用定向 --addr）")
        return False
    time.sleep(0.5)                    # 等 ISP 启动

    # 2) 0x31 Begin（可重发：每次都复位升级状态）
    r, pid = _tx_retry(t, lambda p: pp.upgrade_begin(addr, p, length, crc, entry), pid)
    if r is None:
        log(f"{tag} Begin 失败：ISP 未接受长度/CRC/入口参数")
        return False
    log(f"{tag} Begin OK，总长 {length} 字节")

    # 3) 0x32 Data：16B/包，失败重发（ISP 对重复包直接确认）
    off = 0
    next_report = 0
    while off < length:
        chunk = data[off:off + 16]
        r, pid = _tx_retry(
            t,
            lambda p, o=off, c=chunk: pp.upgrade_data(addr, p, o, c),
            pid, tries=3, timeout=1.0)
        if r is None:
            log(f"{tag} 偏移 0x{off:04X} 失败：升级中止，请重新执行 upgrade")
            return False
        off += len(chunk)
        if progress is not None and off >= next_report:
            progress(addr, off, length)
            next_report = off + max(1024, length // 16)
    if progress is not None:
        progress(addr, length, length)

    # 4) 0x33 Finish：芯片按 Flash 实际内容重算 CRC32，可能数秒
    log(f"{tag} 0x33 Finish（校验 CRC32，可能数秒）...")
    r = None
    try:
        rsp = t.transact(pp.upgrade_finish(addr, pid, crc), timeout=30.0)
        r = rsp[0] if rsp else None
    except Exception as exc:            # noqa: BLE001 - 读超时统一按“无应答”处理
        log(f"{tag} 等待 Finish 应答异常：{exc}")
    if r is not None and r.status != pp.STATUS_OK:
        log(f"{tag} 校验失败：status=0x{r.status:02X}（数据不一致，请重新升级）")
        return False

    # 5) 确认飞达已跳回应用（应答丢失时以 version 为准）
    if addr == pp.BROADCAST:
        # 广播 0x03 会被总线上所有飞达应答而撞车，无法可靠复核；以 Finish OK 为准
        log(f"{tag} 已收到 Finish OK；广播目标不做 version 复核")
        return True
    deadline = time.time() + 10.0
    pid = 0x60
    while time.time() < deadline:
        v = t.transact(pp.get_version(addr, pid), timeout=0.5)
        if v and len(v[0].payload) >= 2:
            log(f"{tag} 升级成功：协议版本={v[0].payload[1]}")
            return True
        pid = (pid + 1) & 0xFF
    log(f"{tag} 升级数据已校验通过，但 version 无应答；请断电重上电后再确认")
    return False


def cmd_upgrade(t, args) -> int:
    """0x30–0x33 在线升级：把 feeder_image.hex 的应用区写入飞达并校验。

    数据来源是合并镜像 0xFE00 启动信息里的长度/CRC/入口，上传 0x0000..len-1
    的原始内容（已包含 0x0000 = LJMP 用户 ISP 入口 的补丁）。
    """
    if isinstance(t, SimTransport):
        print("upgrade 只能对真机执行（模拟器不实现 0x30–0x33）")
        return 2

    uuid = None
    if args.uuid:
        try:
            uuid = bytes.fromhex(args.uuid.replace("-", ""))
        except ValueError:
            print("UUID 格式无效")
            return 2
        if len(uuid) != pp.UUID_LEN:
            print("UUID 必须是 12 字节")
            return 2

    try:
        length, crc, entry, data = load_upgrade_image(args.image)
    except (ValueError, SystemExit) as exc:
        print(exc)
        return 2

    target = f"UUID {uuid.hex().upper()}" if uuid else f"槽位 0x{args.addr:02X}"
    print(f"镜像: {args.image}")
    print(f"  长度={length}  入口={entry.hex(' ').upper()}  CRC32=0x{crc:08X}")
    print(f"  目标={target}  数据发往 0x{args.addr:02X}")
    print("升级期间不要断电。")
    ok = do_upgrade(
        t, args.addr, length, crc, entry, data, uuid=uuid,
        log=print,
        progress=lambda a, off, total: print(
            f"  {off}/{total} ({off * 100 // total}%)", end="\r", flush=True))
    print()
    return 0 if ok else 2


def cmd_flashread(t, args) -> int:
    """临时工装（0x1D）：读芯片 Flash。固件单次最多 16B，这里自动分包。"""
    at = args.at
    left = args.length
    out = bytearray()
    while left > 0:
        n = min(left, 16)
        r = t.transact(pp.flash_read(args.addr, 0x7D, at, n), timeout=0.5)
        if not r:
            print("无应答（地址不对 / 未烧新固件）")
            return 1
        if r[0].status != pp.STATUS_OK:
            print(f"失败：status=0x{r[0].status:02X}")
            return 2
        data = r[0].payload[1:]
        if len(data) != n:
            print(f"应答长度异常：要 {n} 字节，收到 {len(data)}")
            return 2
        out += data
        at += n
        left -= n
    for off in range(0, len(out), 16):
        chunk = out[off:off + 16]
        print(f"0x{args.at + off:04X}  {chunk.hex(' ').upper()}")
    return 0


def cmd_flashcrc(t, args) -> int:
    """临时工装：读 0xFE00 启动信息并按其中的长度计算芯片 Flash CRC32 对比。"""
    length = args.length
    stored = None
    if length is None:
        h = t.transact(pp.flash_read(args.addr, 0x7C, 0xFE00, 11), timeout=0.5)
        if not h or h[0].status != pp.STATUS_OK or len(h[0].payload) < 12:
            print("读 0xFE00 启动信息失败（无应答 / 地址不对 / 未烧新固件）")
            return 1
        hb = h[0].payload[1:12]
        print(f"0xFE00 启动信息: {hb.hex(' ').upper()}")
        if hb[0] != 0x46 or hb[1] != 0x57:
            print("magic 不是 'FW' → 启动信息没有烧进 0xFE00")
            return 2
        length = (hb[5] << 8) | hb[6]
        stored = int.from_bytes(hb[7:11], "big")
    print(f"计算 0x0000..0x{length - 1:04X} 的 CRC32（芯片侧约 1s）...")
    r = t.transact(pp.flash_crc(args.addr, 0x7E, length), timeout=5.0)
    if not r:
        print("无应答（地址不对 / 未烧新固件 / 主板 M485 读超时）")
        return 1
    if r[0].status != pp.STATUS_OK:
        print(f"失败：status=0x{r[0].status:02X}")
        return 2
    crc = int.from_bytes(r[0].payload[1:5], "big")
    print(f"芯片 CRC32 = 0x{crc:08X}")
    if stored is not None:
        if crc == stored:
            print("与启动信息一致：烧录内容与合并镜像相同，ISP 校验应通过")
            return 0
        print(f"与启动信息 0x{stored:08X} 不一致：芯片内容与镜像不同")
        return 2
    print("与构建输出里的 crc32 对比：一致 = 烧录内容正确；不一致 = 有差异")
    return 0


# ---------------------------------------------------------------- 入口
def cmd_demo(t, args) -> int:
    """一条龙：扫描 → 编址 → 初始化 → 送料 → 查询结果（M3 联调用）。"""
    print("--- 1) 扫描未编址飞达 (0xC3) ---")
    uuid = None
    deadline = time.time() + 0.5
    pid = 0x01
    while time.time() < deadline and uuid is None:
        for p in t.transact(pp.uninitialized_feeders_respond(pid)):
            if len(p.payload) >= 13:
                uuid = p.payload[1:13]
                break
        pid = (pid + 1) & 0xFF
    if uuid is None:
        print("未发现未编址飞达")
        return 1
    print(f"uuid={_uuid_text(uuid)}")

    slot = args.slot if args.slot is not None else 0x05
    print(f"--- 2) 编址到槽位 0x{slot:02X} (0xC2) ---")
    if not _print_response(t.transact(pp.program_feeder_floor(uuid, slot, 0x02))):
        return 2

    print("--- 3) 初始化 (0x01 + 0x02) ---")
    r = t.transact(pp.get_feeder_id(slot, 0x03))
    if not r or len(r[0].payload) < 13:
        print("读 UUID 失败")
        return 3
    if not _print_response(t.transact(pp.initialize_feeder(slot, 0x04, r[0].payload[1:13]))):
        return 3

    print(f"--- 4) 送料 {args.mm}mm (0x04) ---")
    args.addr = slot
    args.wait = True
    return cmd_feed(t, args, True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="LumenPnP RS485 飞达工具")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--port", help="串口，如 COM7（USB-RS485 适配器）或 COM3（主板 USB）")
    g.add_argument("--sim", action="store_true", help="使用进程内模拟器")
    p.add_argument("--m485", action="store_true",
                   help="经贴片机主板 M485 桥接（没有 USB-RS485 适配器时使用）")
    p.add_argument("--baud", type=int, default=115200,
                   help="--m485 模式的主板串口波特率（默认 115200）")
    p.add_argument("--addr", type=lambda s: int(s, 0), default=pp.BROADCAST,
                   help="飞达槽位地址（默认广播 0xFF）")
    p.add_argument("--slot", type=lambda s: int(s, 0), default=None,
                   help="program 子命令要写入的槽位地址")
    p.add_argument("--uuid", help="12 字节 UUID，可带 - 分隔（upgrade 时按 UUID 定向，可升级未编址飞达）")
    p.add_argument("--debug", action="store_true", help="打印主板桥/串口原始收发")
    p.add_argument("--sim-address", type=lambda s: int(s, 0), default=0x00,
                   help="模拟器上电时已存的地址（0=未编址）")
    p.add_argument("--sim-init", action="store_true",
                   help="模拟飞达直接置为已初始化（免硬件演示 feed/trim/status）")

    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="广播扫描未编址飞达")
    s.add_argument("--seconds", type=float, default=2.0)
    s.add_argument("--program", type=lambda x: int(x, 0), default=None,
                   help="从该槽位号开始依次编址")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("init", help="0x01+0x02：读取 UUID 并初始化")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("feed", help="向前送料")
    s.add_argument("--mm", type=float, required=True, help="送料距离，如 4 或 2")
    s.add_argument("--wait", action="store_true", help="等待并轮询 0x06")
    s.set_defaults(func=lambda t, a: cmd_feed(t, a, True))

    s = sub.add_parser("back", help="反向退带")
    s.add_argument("--mm", type=float, required=True)
    s.add_argument("--wait", action="store_true")
    s.set_defaults(func=lambda t, a: cmd_feed(t, a, False))

    s = sub.add_parser("status", help="查询最近送料结果")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("identify", help="按 UUID 闪灯定位")
    s.set_defaults(func=cmd_identify)

    s = sub.add_parser("version", help="读协议版本")
    s.set_defaults(func=cmd_version)

    s = sub.add_parser("diag", help="VENDOR 0x04 诊断")
    s.set_defaults(func=cmd_diag)

    s = sub.add_parser("cal", help="VENDOR 0x03 编码器标定")
    s.add_argument("--ticks", type=int, default=None, help="写入 ticks/mm（省略为只读）")
    s.set_defaults(func=cmd_cal)

    s = sub.add_parser("flags", help="VENDOR 0x05 剥膜自检开关（省略参数为只读）")
    s.add_argument("--peel-check", action=argparse.BooleanOptionalAction, default=None,
                   help="省略=只读；显式给出才写入（需 --yes）")
    s.add_argument("--yes", action="store_true", help="确认写入")
    s.set_defaults(func=cmd_flags)

    s = sub.add_parser("counters", help="VENDOR 0x02 读送料次数 / 堵转计数")
    s.set_defaults(func=cmd_counters)

    s = sub.add_parser("reset-count", help="VENDOR 0x06 送料计数清零")
    s.add_argument("--yes", action="store_true", help="确认清零（不可恢复）")
    s.set_defaults(func=cmd_reset_counters)

    s = sub.add_parser("trim", help="VENDOR 0x07/0x08 读写 2mm 半行程角度（4mm 为完整行程）")
    s.add_argument("deg", nargs="?", type=int, default=None,
                   help="写入的半行程角度（72~108），省略为只读")
    s.add_argument("--default", action="store_true",
                   help=f"恢复出厂默认 {pp.SPAN_DEG_DEFAULT}°")
    s.add_argument("--yes", action="store_true", help="确认写入")
    s.set_defaults(func=cmd_trim)

    s = sub.add_parser("address", help="0xC0 按 UUID 查询槽位地址")
    s.set_defaults(func=cmd_address)

    s = sub.add_parser("program", help="0xC2 按 UUID 写入槽位地址")
    s.set_defaults(func=cmd_program)

    s = sub.add_parser("monitor", help="只收不发：打印总线原始字节（诊断发送通路）")
    s.add_argument("--seconds", type=float, default=3.0)
    s.set_defaults(func=cmd_monitor)

    s = sub.add_parser("raw", help="发送任意十六进制帧")
    s.add_argument("hex", help="如 2B1347010A03")
    s.set_defaults(func=cmd_raw)

    s = sub.add_parser("selftest", help="[验证固件] IAP 擦写自测")
    s.add_argument("--at", type=lambda x: int(x, 0), default=0x8000,
                   help="Flash 逻辑地址（默认 0x8000）")
    s.add_argument("--no-erase", action="store_true", help="只读，不擦写")
    s.set_defaults(func=cmd_selftest)

    s = sub.add_parser("enterisp", help="[工装] 0x2E 跳用户 ISP 并验证跳回")
    s.set_defaults(func=cmd_enter_isp)

    s = sub.add_parser("upgrade", help="[阶段2] 0x30–0x33 在线升级应用固件")
    s.add_argument("--image", required=True,
                   help="合并镜像，如 firmware/build/feeder_image.hex")
    s.set_defaults(func=cmd_upgrade)

    s = sub.add_parser("flashread", help="[工装] 0x1D 读芯片 Flash（≤16B）")
    s.add_argument("--at", type=lambda x: int(x, 0), required=True, help="起始地址")
    s.add_argument("--len", dest="length", type=lambda x: int(x, 0), default=16,
                   help="字节数（≤16）")
    s.set_defaults(func=cmd_flashread)

    s = sub.add_parser("flashcrc", help="[工装] 0x1C 计算芯片 Flash CRC32")
    s.add_argument("--len", dest="length", type=lambda x: int(x, 0), default=None,
                   help="覆盖长度；省略则从 0xFE00 启动信息读取")
    s.set_defaults(func=cmd_flashcrc)

    s = sub.add_parser("demo", help="一条龙联调：扫描→编址→初始化→送料")
    s.add_argument("--mm", type=float, default=4.0)
    s.set_defaults(func=cmd_demo)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    global DEBUG
    DEBUG = args.debug
    if args.cmd in ("identify", "address", "program") and not args.uuid:
        raise SystemExit("该命令需要 --uuid")
    if args.cmd == "program" and args.slot is None:
        raise SystemExit("program 需要 --slot")

    if args.sim:
        t = SimTransport(address=args.sim_address, initialized=args.sim_init)
    elif args.m485:
        t = M485Transport(args.port, args.baud)
    else:
        t = SerialTransport(args.port)
    try:
        return args.func(t, args)
    finally:
        t.close()


if __name__ == "__main__":
    sys.exit(main())
