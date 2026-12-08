"""限额复现/测量脚本（独立进程，启动即设置 RLIMIT_AS=128MiB）。

用法：
  python3 -I tools/measure_compare.py <图1> <图2> [差异输出路径] [--bytes]

默认以【文件流】方式喂给比对器（与网页上传路径一致，整份文件不驻留
内存）；加 --bytes 则先整体读入字节串（旧路径，用于对照）。
打印：退出方式、ru_maxrss 峰值、耗时、差异像素数。
"""

import os
import resource
import sys
import time

sys.path.insert(0, "/workspace")

from app.compare import compare_pngs  # noqa: E402
from app.pngcodec import PNGError  # noqa: E402

LIMIT_BYTES = 128 * 1024 * 1024


def main():
    resource.setrlimit(resource.RLIMIT_AS, (LIMIT_BYTES, LIMIT_BYTES))
    args = [a for a in sys.argv[1:] if a != "--bytes"]
    use_bytes = "--bytes" in sys.argv
    p1, p2 = args[0], args[1]
    out_path = args[2] if len(args) > 2 else "/tmp/diff_out.png"

    if use_bytes:
        with open(p1, "rb") as f:
            s1 = f.read()
        with open(p2, "rb") as f:
            s2 = f.read()
        mode = "bytes"
    else:
        s1 = open(p1, "rb")
        s2 = open(p2, "rb")
        mode = "stream"

    t0 = time.perf_counter()
    try:
        with open(out_path, "wb") as out:
            result = compare_pngs(s1, s2, out)
    except Exception as e:  # noqa: BLE001
        dt = time.perf_counter() - t0
        peak_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        print(f"FAIL mode={mode} after {dt:.3f}s peak_rss={peak_kib} KiB")
        print(f"ERROR TYPE: {type(e).__name__}")
        print(f"MESSAGE: {e}")
        sys.exit(2)
    dt = time.perf_counter() - t0
    peak_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(
        f"OK mode={mode} {dt:.3f}s peak_rss={peak_kib} KiB "
        f"({peak_kib / 1024:.1f} MiB) "
        f"diffs={result.diff_count} size={result.width}x{result.height} "
        f"out={os.path.getsize(out_path)} bytes"
    )


if __name__ == "__main__":
    main()
