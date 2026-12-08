"""两张 PNG 的流式比对。

两张图各自逐行解码、逐行比对，差异图逐行编码写出。
任一时刻内存中的像素行数恒定（每图当前行 + 上一行），
像素缓冲不随图高增长。两个行生成器都耗尽（即两张图都
校验到 IEND）之后，本函数才返回结果。

输入既可以是字节串，也可以是二进制文件对象（上传流）；
传文件对象时整份上传数据不会驻留内存，内存占用与
单个 IDAT 的大小无关。
"""

from collections import namedtuple

from .pngcodec import PNGImage, StreamingPNGWriter

CompareResult = namedtuple("CompareResult", ["diff_count", "width", "height"])


class CompareError(Exception):
    """两张图之间的约束不满足（如尺寸不一致）。"""


def _next_or_none(it):
    try:
        return next(it)
    except StopIteration:
        return None


def compare_pngs(source1, source2, out_fileobj):
    """比对两张 PNG，把黑白差异图（白=改动）写入 out_fileobj。

    source1/source2 可以是字节串或二进制文件对象。
    返回 CompareResult。任何校验错误以 PNGError/CompareError 抛出，
    此时 out_fileobj 中的内容不完整，调用方应丢弃。
    """
    img1 = PNGImage(source1, label="图1：")
    img2 = PNGImage(source2, label="图2：")
    if (img1.width, img1.height) != (img2.width, img2.height):
        raise CompareError(
            f"尺寸不一致：图1 为 {img1.width}×{img1.height}，"
            f"图2 为 {img2.width}×{img2.height}，无法比对。"
        )
    w, h = img1.width, img1.height
    writer = StreamingPNGWriter(w, h, out_fileobj)
    it1, it2 = img1.rows(), img2.rows()
    zero_row = bytes(w)
    diff_count = 0
    while True:
        # 两个迭代器都耗尽才结束：保证两张图都校验到末尾
        r1 = _next_or_none(it1)
        r2 = _next_or_none(it2)
        if r1 is None and r2 is None:
            break
        if r1 is None or r2 is None:
            # 高度相同则不会发生；防御性处理
            raise CompareError("两张图的行数不一致。")
        if r1 == r2:
            writer.write_row(zero_row)
            continue
        # 逐字节比较，仅在真实改动处置白；不引入大整数等额外大对象
        drow = bytearray(w)
        n = 0
        for i in range(w):
            if r1[i] != r2[i]:
                drow[i] = 0xFF  # 白色标出改动
                n += 1
        diff_count += n
        writer.write_row(drow)
    writer.finish()
    return CompareResult(diff_count, w, h)
