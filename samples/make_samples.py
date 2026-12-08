"""生成演示样例（确定性，可重复生成）：

- sampleA.png            基准图：滤波 0、单 IDAT、level 6
- sampleB.png            与 A 像素完全相同，但每行轮换 5 种滤波、level 9、
                         IDAT 切成 11 字节小块（同图异编码）
- sampleC.png            与 A 相比仅 1 个像素不同
- sampleD_truncated.png  A 的尾部截断版本（缺 IEND 与部分 IDAT 数据）

用法：python3 -m samples.make_samples
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.pngcodec import encode_png  # noqa: E402

W, H = 480, 360
CHANGE_AT = (271, 183)  # (x, y)，sampleC 相对 sampleA 的唯一改动像素


def base_rows():
    rows = []
    for y in range(H):
        row = bytearray(W)
        for x in range(W):
            v = (x * 255) // (W - 1)  # 横向渐变
            v = (v + (y * 128) // (H - 1)) // 2  # 叠加纵向亮度
            row[x] = v
        rows.append(row)
    # 深色矩形、浅色矩形
    for y in range(40, 120):
        for x in range(60, 220):
            rows[y][x] = 30
    for y in range(150, 300):
        for x in range(300, 430):
            rows[y][x] = 220
    # 两条斜线
    for i in range(200):
        rows[30 + i][40 + i] = 255
        rows[330 - i][40 + i] = 0
    # 模拟文字行（深浅相间的短划）
    for y in (140, 158, 310):
        for x in range(60, 260, 6):
            for dx in range(4):
                rows[y][x + dx] = 10
                rows[y + 6][x + dx] = 200
    return rows


def main():
    out_dir = os.path.dirname(os.path.abspath(__file__))
    rows = base_rows()

    a = encode_png(W, H, rows, filter_types=[0], level=6)
    b = encode_png(W, H, rows, filter_types=[0, 1, 2, 3, 4], level=9, idat_chunk_size=11)

    x, y = CHANGE_AT
    rows_c = [bytearray(r) for r in rows]
    rows_c[y][x] = 255 - rows_c[y][x]
    c = encode_png(W, H, rows_c, filter_types=[0], level=6)

    d = a[: len(a) - 40]  # 尾部截断：去掉 IEND（12 字节）并切入 IDAT 数据

    for name, data in [
        ("sampleA.png", a),
        ("sampleB.png", b),
        ("sampleC.png", c),
        ("sampleD_truncated.png", d),
    ]:
        path = os.path.join(out_dir, name)
        with open(path, "wb") as f:
            f.write(data)
        print(f"{name}: {len(data)} 字节")


if __name__ == "__main__":
    main()
