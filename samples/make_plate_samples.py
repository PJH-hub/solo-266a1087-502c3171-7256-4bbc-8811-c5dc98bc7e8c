"""生成印前大版样（2048×8192，8 位灰度）的两种 IDAT 分块变体，供本地复现验证。

同一对像素、仅 IDAT 分块不同的两个文件：

- plate_single_idat.png   全部压缩数据放进【一个】IDAT（复现线上 128 MiB
                          地址空间限额下两个约 16 MiB IDAT 导致 500 的场景）
- plate_split_idat.png    同一像素内容，IDAT 切成 64 KiB 小块（分块变体）

另生成两份用于错误处理验证：
- plate_crc_bad.png       尾部 IDAT 的 CRC 被故意改坏
- plate_truncated.png     尾部截断（缺 IEND，并切入最后一个 IDAT）

用法：python3 -m samples.make_plate_samples
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.pngcodec import encode_png  # noqa: E402

W, H = 2048, 8192
SPLIT_IDAT_SIZE = 64 * 1024  # 分块变体：每个 IDAT 64 KiB

# 与基准版样不同的若干改动像素（相对 plate_split 侧的改动集合）
CHANGES = [
    (100, 200),
    (777, 1024),
    (2047, 8191),
    (0, 0),
    (1500, 4000),
]


def base_rows():
    """确定性的合成版样：伪随机网点 + 色块/线条。

    纯结构图案压缩率过高（不到 0.3 MiB），无法复现“单个约 16 MiB 的
    IDAT”。加入确定性 LCG 伪随机噪声后，压缩数据约 16 MiB 量级，
    与真实印前版样（含网屏噪声）一致。
    """
    rng_state = 0x12345678
    rows = []
    for y in range(H):
        row = bytearray(W)
        for x in range(W):
            rng_state = (rng_state * 1103515245 + 12345) & 0x7FFFFFFF
            noise = rng_state >> 23  # 9 位伪随机数
            row[x] = (noise + ((x * 7 + y * 13) & 0x3F)) & 0xFF
        rows.append(row)
    for y in range(1000, 3000):
        for x in range(300, 900):
            rows[y][x] = 24
    for y in range(5000, 7000):
        for x in range(1200, 1900):
            rows[y][x] = 232
    for i in range(0, H, 37):
        for x in range(0, W, 97):
            rows[i][x] = 0
    return rows


def changed_rows(base):
    out = [bytearray(r) for r in base]
    for x, y in CHANGES:
        out[y][x] = 255 - out[y][x]
    return out


def corrupt_tail_crc(png):
    """把最后一个 IDAT 的 CRC 翻一个字节，返回 (新字节串, CRC 偏移, 块起始偏移)。"""
    data = bytearray(png)
    pos = 8
    last_idat = None
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        ctype = bytes(data[pos + 4 : pos + 8])
        if ctype == b"IDAT":
            last_idat = pos
        pos += 12 + length
        if ctype == b"IEND":
            break
    assert last_idat is not None
    length = int.from_bytes(data[last_idat : last_idat + 4], "big")
    crc_off = last_idat + 8 + length  # CRC 占该块最后 4 字节
    assert crc_off + 4 <= len(data)
    data[crc_off] ^= 0xFF
    return bytes(data), crc_off, last_idat


def main():
    out_dir = os.path.dirname(os.path.abspath(__file__))
    base = base_rows()
    modified = changed_rows(base)

    single = encode_png(W, H, modified, filter_types=[0], level=6)
    split = encode_png(
        W, H, modified, filter_types=[0], level=6, idat_chunk_size=SPLIT_IDAT_SIZE
    )
    # 基准版样（未改动）也各出一份，便于两两组合比对
    base_single = encode_png(W, H, base, filter_types=[0], level=6)
    base_split = encode_png(
        W, H, base, filter_types=[0], level=6, idat_chunk_size=SPLIT_IDAT_SIZE
    )

    crc_bad, crc_off, chunk_off = corrupt_tail_crc(single)
    truncated = single[: len(single) - 40]  # 去 IEND 并切入末尾 IDAT

    files = {
        "plate_base_single_idat.png": base_single,
        "plate_base_split_idat.png": base_split,
        "plate_single_idat.png": single,
        "plate_split_idat.png": split,
        "plate_crc_bad.png": crc_bad,
        "plate_truncated.png": truncated,
    }
    for name, blob in files.items():
        with open(os.path.join(out_dir, name), "wb") as f:
            f.write(blob)
        print(f"{name}: {len(blob)} 字节")
    print(f"plate_crc_bad.png 损坏 CRC 偏移=0x{crc_off:X}，IDAT 块起始=0x{chunk_off:X}")
    print("single 变体 IDAT 数=1；split 变体按 64KiB 切分多个 IDAT")


if __name__ == "__main__":
    main()
