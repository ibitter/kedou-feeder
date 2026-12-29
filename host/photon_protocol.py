"""photon_protocol.py - Photon 飞达协议帧编解码（与固件/OpenPnP 一致的字节级实现）

帧结构（5 字节头 + 载荷）：
    0 toAddress   目的地址（控制器 0x00 / 广播 0xFF / 飞达 0x01..0xFE）
    1 fromAddress 源地址（主机发命令恒为 0x00）
    2 packetId    事务号，飞达应答时原样回显
    3 payloadLen  载荷字节数
    4 crc8        CRC-8（多项式 0x07，初值 0，不反射），覆盖头 4 字节 + 全部载荷
    5..           payload，payload[0] 为命令 ID（请求）或 status（应答）
"""
from __future__ import annotations

from dataclasses import dataclass, field

CONTROLLER = 0x00
BROADCAST = 0xFF

CMD_GET_FEEDER_ID = 0x01
CMD_INITIALIZE_FEEDER = 0x02
CMD_GET_VERSION = 0x03
CMD_MOVE_FEED_FORWARD = 0x04
CMD_MOVE_FEED_BACKWARD = 0x05
CMD_MOVE_FEED_STATUS = 0x06
CMD_VENDOR_OPTIONS = 0xBF
CMD_GET_FEEDER_ADDRESS = 0xC0
CMD_IDENTIFY_FEEDER = 0xC1
CMD_PROGRAM_FEEDER_FLOOR = 0xC2
CMD_UNINITIALIZED_RESPOND = 0xC3
CMD_GET_FW_VERSION = 0x34      # 非官方：读固件版本（可选 UUID 定向）
CMD_ENTER_ISP = 0x2E          # 临时工装：跳用户 ISP（阶段 1 验证用）
CMD_FLASH_CRC = 0x1C          # 临时工装：Flash CRC32
CMD_FLASH_READ = 0x1D         # 临时工装：读 Flash（≤16B）

# 在线升级（阶段 2）：0x30 由应用处理，0x31–0x33 由用户 ISP 处理
CMD_UPGRADE_ENTER = 0x30
CMD_UPGRADE_BEGIN = 0x31
CMD_UPGRADE_DATA = 0x32
CMD_UPGRADE_FINISH = 0x33

STATUS_OK = 0x00
STATUS_WRONG_FEEDER_ID = 0x01
STATUS_COULDNT_REACH = 0x02
STATUS_UNINITIALIZED_FEEDER = 0x03
STATUS_FEEDING_IN_PROGRESS = 0x04
STATUS_FAIL = 0x05
STATUS_TIMEOUT = 0xFE
STATUS_UNKNOWN_ERROR = 0xFF

UUID_LEN = 12
VENDOR_OPTIONS_LEN = 20


def crc8(data: bytes) -> int:
    """CRC-8/ATM（poly 0x07, init 0, 不反射, 不异或输出）。"""
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


@dataclass
class Packet:
    to: int
    frm: int
    packet_id: int
    payload: bytes = field(default_factory=bytes)

    def encode(self) -> bytes:
        head = bytes([self.to, self.frm, self.packet_id, len(self.payload)])
        return head + bytes([crc8(head + self.payload)]) + bytes(self.payload)

    @property
    def to_hex(self) -> str:
        return self.encode().hex().upper()

    @classmethod
    def decode(cls, data: bytes) -> "Packet | None":
        """严格解析：长度必须精确匹配 5+payloadLen，CRC 必须正确。"""
        if len(data) < 5:
            return None
        plen = data[3]
        if len(data) != 5 + plen:
            return None
        if crc8(data[:4] + data[5:]) != data[4]:
            return None
        return cls(data[0], data[1], data[2], bytes(data[5:]))

    @property
    def status(self) -> int:
        return self.payload[0] if self.payload else STATUS_UNKNOWN_ERROR


# ---------------- 命令构造器（主机侧） ----------------
def get_feeder_id(addr: int, pid: int) -> Packet:
    return Packet(addr, CONTROLLER, pid, bytes([CMD_GET_FEEDER_ID]))


def initialize_feeder(addr: int, pid: int, uuid: bytes) -> Packet:
    return Packet(addr, CONTROLLER, pid, bytes([CMD_INITIALIZE_FEEDER]) + uuid)


def get_version(addr: int, pid: int) -> Packet:
    return Packet(addr, CONTROLLER, pid, bytes([CMD_GET_VERSION]))


def move_feed_forward(addr: int, pid: int, tenths_mm: int) -> Packet:
    return Packet(addr, CONTROLLER, pid, bytes([CMD_MOVE_FEED_FORWARD, tenths_mm & 0xFF]))


def move_feed_backward(addr: int, pid: int, tenths_mm: int) -> Packet:
    return Packet(addr, CONTROLLER, pid, bytes([CMD_MOVE_FEED_BACKWARD, tenths_mm & 0xFF]))


def move_feed_status(addr: int, pid: int) -> Packet:
    return Packet(addr, CONTROLLER, pid, bytes([CMD_MOVE_FEED_STATUS]))


def get_fw_version(addr: int, pid: int, uuid: bytes | None = None) -> Packet:
    """0x34：读固件版本。带 uuid 时可用广播寻址（未编址飞达也能读）。

    应答 payload = [status, major, minor]。
    """
    payload = bytes([CMD_GET_FW_VERSION])
    if uuid is not None:
        if len(uuid) != UUID_LEN:
            raise ValueError("UUID 必须是 12 字节")
        payload += bytes(uuid)
    return Packet(addr, CONTROLLER, pid, payload)


def vendor_options(addr: int, pid: int, options: bytes) -> Packet:
    opts = bytes(options[:VENDOR_OPTIONS_LEN]).ljust(VENDOR_OPTIONS_LEN, b"\x00")
    return Packet(addr, CONTROLLER, pid, bytes([CMD_VENDOR_OPTIONS]) + opts)


def vendor_read_counters(addr: int, pid: int) -> Packet:
    """VENDOR 0x02：读堵转计数与累计送料次数。"""
    return vendor_options(addr, pid, bytes([0x02]))


def vendor_reset_counters(addr: int, pid: int) -> Packet:
    """VENDOR 0x06：送料次数与堵转计数清零。"""
    return vendor_options(addr, pid, bytes([0x06]))


def vendor_get_feed_trim(addr: int, pid: int) -> Packet:
    """VENDOR 0x07：读 2mm 半行程角度（4mm 为一个完整 0°→180° 行程，µs）。"""
    return vendor_options(addr, pid, bytes([0x07]))


def vendor_set_feed_trim(addr: int, span_us: int, pid: int) -> Packet:
    """VENDOR 0x08：写 2mm 半行程角度；span_us=0 表示恢复出厂默认。"""
    return vendor_options(addr, pid,
                          bytes([0x08, (span_us >> 8) & 0xFF, span_us & 0xFF]))


# 2mm 半行程的角度 ↔ 脉宽换算：0~180° 对应 500~2500µs，即 1° ≈ 11.11µs
# 出厂默认 95° = 1056µs（= v3.7 的「90° 基准 + 5° 间隙补偿」）
SPAN_DEG_DEFAULT = 95
SPAN_DEG_MIN = 72
SPAN_DEG_MAX = 108


def deg_to_span_us(deg: float) -> int:
    """角度（°）→ 2mm 半行程脉宽跨度（µs），四舍五入到整数 µs。"""
    return int(round(deg * 2000.0 / 180.0))


def span_us_to_deg(span_us: int) -> int:
    """脉宽跨度（µs）→ 角度（°），四舍五入到 1°。"""
    return int(round(span_us * 180.0 / 2000.0))


def get_feeder_address(uuid: bytes, pid: int) -> Packet:
    return Packet(BROADCAST, CONTROLLER, pid, bytes([CMD_GET_FEEDER_ADDRESS]) + uuid)


def identify_feeder(uuid: bytes, pid: int) -> Packet:
    return Packet(BROADCAST, CONTROLLER, pid, bytes([CMD_IDENTIFY_FEEDER]) + uuid)


def program_feeder_floor(uuid: bytes, new_addr: int, pid: int) -> Packet:
    return Packet(BROADCAST, CONTROLLER, pid,
                  bytes([CMD_PROGRAM_FEEDER_FLOOR]) + uuid + bytes([new_addr]))


def uninitialized_feeders_respond(pid: int) -> Packet:
    return Packet(BROADCAST, CONTROLLER, pid, bytes([CMD_UNINITIALIZED_RESPOND]))


def enter_isp(addr: int, pid: int) -> Packet:
    """临时工装（0x2E）：应答后飞达跳进用户 ISP，再跳回应用。"""
    return Packet(addr, CONTROLLER, pid, bytes([CMD_ENTER_ISP]))


def upgrade_enter(addr: int, pid: int, uuid: bytes | None = None) -> Packet:
    """0x30 EnterBoot：应用擦除 0xFE00 启动信息后跳用户 ISP。

    带 uuid 时可用广播地址发送（未编址飞达也能升级，只有 UUID 匹配者响应）；
    不带 uuid 时必须是定向地址。
    """
    payload = bytes([CMD_UPGRADE_ENTER])
    if uuid is not None:
        if len(uuid) != UUID_LEN:
            raise ValueError("UUID 必须是 12 字节")
        payload += bytes(uuid)
    return Packet(addr, CONTROLLER, pid, payload)


def upgrade_begin(addr: int, pid: int, length: int, crc32: int, entry: bytes) -> Packet:
    """0x31 Begin：len(2B 大端) + crc32(4B 大端) + 入口 3B（02 AH AL）。"""
    if len(entry) != 3:
        raise ValueError("entry 必须是 3 字节的 LJMP 指令")
    payload = bytes([CMD_UPGRADE_BEGIN,
                     (length >> 8) & 0xFF, length & 0xFF,
                     (crc32 >> 24) & 0xFF, (crc32 >> 16) & 0xFF,
                     (crc32 >> 8) & 0xFF, crc32 & 0xFF]) + bytes(entry)
    return Packet(addr, CONTROLLER, pid, payload)


def upgrade_data(addr: int, pid: int, offset: int, data: bytes) -> Packet:
    """0x32 Data：offset(2B 大端) + ≤16B 数据，必须顺序写入。"""
    if len(data) > 16:
        raise ValueError("单包数据不能超过 16 字节")
    return Packet(addr, CONTROLLER, pid,
                  bytes([CMD_UPGRADE_DATA,
                         (offset >> 8) & 0xFF, offset & 0xFF]) + bytes(data))


def upgrade_finish(addr: int, pid: int, crc32: int) -> Packet:
    """0x33 Finish：crc32(4B 大端)；校验通过后 ISP 写启动信息并跳应用。"""
    return Packet(addr, CONTROLLER, pid,
                  bytes([CMD_UPGRADE_FINISH,
                         (crc32 >> 24) & 0xFF, (crc32 >> 16) & 0xFF,
                         (crc32 >> 8) & 0xFF, crc32 & 0xFF]))


def flash_read(addr: int, pid: int, at: int, length: int) -> Packet:
    """临时工装（0x1D）：读 Flash，length ≤ 16。"""
    return Packet(addr, CONTROLLER, pid,
                  bytes([CMD_FLASH_READ, (at >> 8) & 0xFF, at & 0xFF, length & 0xFF]))


def flash_crc(addr: int, pid: int, length: int) -> Packet:
    """临时工装（0x1C）：CRC32(0x0000..length-1)，返回 4 字节大端。"""
    return Packet(addr, CONTROLLER, pid,
                  bytes([CMD_FLASH_CRC, (length >> 8) & 0xFF, length & 0xFF]))


def iap_selftest(addr: int, pid: int, at: int, read_only: bool = False) -> Packet:
    """验证固件专用（0x1F）：在 Flash 逻辑地址 at 处做擦写+回读自测。"""
    return Packet(addr, CONTROLLER, pid,
                  bytes([0x1F, (at >> 8) & 0xFF, at & 0xFF, 1 if read_only else 0]))
