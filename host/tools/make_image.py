#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""make_image.py - 合并应用固件、用户 ISP 与启动信息，生成产线烧录镜像

布局（与 firmware/include/bootinfo.h 一致）：
    0x0000..0xE7FF  应用区（58K）
    0xE800..0xFBFF  用户 ISP（5K）
    0xFC00..0xFDFF  参数区（512B，fe_params_t）
    0xFE00..0xFFFF  启动信息（512B 独立扇区，参数保存/升级都不会擦掉）

启动信息写在 0xFE00：magic('F''W') + 原 0x0000 处 3 字节 LJMP + 应用长度(大端2B)
+ CRC32(大端4B，覆盖 0x0000..len-1 的烧录内容)。

用法：
    python host/tools/make_image.py --app firmware/build/obj/feeder.hex \
        --isp firmware/build/obj/isp.hex -o firmware/build/feeder_image.hex

阶段 1a 默认不改 0x0000（启动链路仍是应用自己的 LJMP）；
加 --patch-reset 后把 0x0000 写成 LJMP 0xE800，并把原 LJMP 存入启动信息。
"""
from __future__ import annotations

import argparse
import sys
import zlib

FLASH_SIZE = 0x10000
APP_MAX_END = 0xE7FF
APP_MIN_LEN = 0x0100
ISP_BASE = 0xE800
ISP_MAX_END = 0xFBFF
BOOT_INFO_BASE = 0xFE00
BOOT_INFO_SIZE = 11
MAGIC0 = 0x46
MAGIC1 = 0x57
LJMP_OPCODE = 0x02


def read_hex(path: str) -> dict[int, int]:
    """解析 Intel HEX（SDCC 的 .ihx / packihx 的 .hex 都是该格式）。"""
    mem: dict[int, int] = {}
    upper = 0
    try:
        with open(path, "r", encoding="ascii") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                if not line.startswith(":"):
                    raise ValueError(f"{path}:{lineno}: 不是 Intel HEX 记录")
                raw = bytes.fromhex(line[1:])
                if len(raw) < 5 or len(raw) != raw[0] + 5:
                    raise ValueError(f"{path}:{lineno}: 记录长度不匹配")
                if sum(raw) & 0xFF:
                    raise ValueError(f"{path}:{lineno}: 校验和错误")
                count, addr, rectype = raw[0], (raw[1] << 8) | raw[2], raw[3]
                data = raw[4:4 + count]
                if rectype == 0x00:
                    for i, b in enumerate(data):
                        mem[upper + addr + i] = b
                elif rectype == 0x01:
                    break
                elif rectype == 0x02:
                    upper = ((data[0] << 8) | data[1]) << 4
                elif rectype == 0x04:
                    upper = ((data[0] << 8) | data[1]) << 16
                else:
                    raise ValueError(f"{path}:{lineno}: 不支持的记录类型 0x{rectype:02X}")
    except OSError as exc:
        raise SystemExit(f"无法读取 {path}: {exc}") from exc
    if not mem:
        raise SystemExit(f"{path} 是空的")
    return mem


def write_hex(mem: bytes, path: str, app_len: int, isp_end: int) -> None:
    """输出 Intel HEX。

    应用区、ISP 区、启动信息所在记录**连续输出**（含 0xFF 填充字节），
    这样烧录器必须把校验覆盖到的每个字节都写成镜像里的值，
    不会因为“空字节保持擦除态/被填充成别的值”导致 CRC32 对不上。
    只有 0x1800..0xE7FF 这类真正的大段空白才跳过。
    """
    lines: list[str] = []
    for addr in range(0, len(mem), 16):
        chunk = mem[addr:addr + 16]
        must = (addr < app_len) or (ISP_BASE <= addr <= isp_end) or \
               (addr <= BOOT_INFO_BASE < addr + 16)
        if not must and all(b == 0xFF for b in chunk):
            continue
        rec = bytes([len(chunk), (addr >> 8) & 0xFF, addr & 0xFF, 0x00]) + chunk
        lines.append(":" + rec.hex().upper() + f"{(-sum(rec)) & 0xFF:02X}")
    lines.append(":00000001FF")
    with open(path, "w", encoding="ascii", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="合并应用 + 用户 ISP + 启动信息")
    ap.add_argument("--app", required=True, help="应用固件（feeder.hex）")
    ap.add_argument("--isp", required=True, help="用户 ISP 固件（isp.hex）")
    ap.add_argument("-o", "--out", required=True, help="输出合并镜像（feeder_image.hex）")
    ap.add_argument("--patch-reset", action="store_true",
                    help="把 0x0000 改成 LJMP 0xE800（阶段 1b 启动链路）")
    args = ap.parse_args(argv)

    app = read_hex(args.app)
    isp = read_hex(args.isp)

    app_start, app_end = min(app), max(app)
    isp_start, isp_end = min(isp), max(isp)

    if app_start != 0x0000:
        raise SystemExit(f"应用镜像必须从 0x0000 开始，实际最小地址 0x{app_start:04X}")
    if app_end > APP_MAX_END:
        raise SystemExit(f"应用镜像越界：最大地址 0x{app_end:04X} > 0x{APP_MAX_END:04X}")
    app_len = app_end + 1
    if app_len < APP_MIN_LEN:
        raise SystemExit(f"应用镜像过小：{app_len} 字节")

    if isp_start != ISP_BASE:
        raise SystemExit(f"ISP 镜像必须从 0x{ISP_BASE:04X} 开始，实际 0x{isp_start:04X}")
    if isp[ISP_BASE] != LJMP_OPCODE:
        raise SystemExit("ISP 0xE800 处不是 LJMP，检查 build.ps1 是否用了 --code-loc 0xE800")
    if isp_end > ISP_MAX_END:
        raise SystemExit(f"ISP 镜像越界：最大地址 0x{isp_end:04X} > 0x{ISP_MAX_END:04X}")

    if app[0] != LJMP_OPCODE:
        raise SystemExit("应用 0x0000 处不是 LJMP 指令，无法取得入口地址")
    entry = bytes([app[0], app[1], app[2]])
    entry_addr = (app[1] << 8) | app[2]

    img = bytearray(b"\xFF" * FLASH_SIZE)
    for a, b in app.items():
        img[a] = b

    if args.patch_reset:
        img[0:3] = bytes([LJMP_OPCODE, ISP_BASE >> 8, ISP_BASE & 0xFF])

    for a, b in isp.items():
        img[a] = b

    if BOOT_INFO_BASE < app_len:
        raise SystemExit("应用区与启动信息区重叠")
    if not (isp_end < BOOT_INFO_BASE):
        raise SystemExit("ISP 镜像覆盖了启动信息 0xFE00，请缩小 ISP")
    if not (isp_end < 0xFC00):
        raise SystemExit("ISP 镜像进入参数区 0xFC00，请缩小 ISP")

    crc = zlib.crc32(bytes(img[:app_len])) & 0xFFFFFFFF
    header = (bytes([MAGIC0, MAGIC1]) + entry +
              len(img[:app_len]).to_bytes(2, "big") + crc.to_bytes(4, "big"))
    assert len(header) == BOOT_INFO_SIZE
    img[BOOT_INFO_BASE:BOOT_INFO_BASE + BOOT_INFO_SIZE] = header

    write_hex(bytes(img), args.out, app_len, isp_end)

    print(f"应用区 : 0x0000..0x{app_len - 1:04X}  ({app_len} 字节), 入口 0x{entry_addr:04X}")
    print(f"用户 ISP: 0x{isp_start:04X}..0x{isp_end:04X}  ({isp_end - isp_start + 1} 字节)")
    print(f"启动信息: 0x{BOOT_INFO_BASE:04X}  len={app_len} crc32=0x{crc:08X} "
          f"entry={entry.hex().upper()}")
    if args.patch_reset:
        print("启动链路: 0x0000 = LJMP 0xE800（阶段 1b）")
    else:
        print("启动链路: 0x0000 仍为应用自己的 LJMP（阶段 1a）")
    print(f"输出    -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
