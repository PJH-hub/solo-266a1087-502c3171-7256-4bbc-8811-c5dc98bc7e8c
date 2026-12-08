"""自实现的 PNG 编解码器。

仅支持本工具需要的格式：8 位、灰度（颜色类型 0）、非隔行、不透明。
压缩/解压使用 zlib（PNG 标准规定的 DEFLATE），其余结构（签名、块、
CRC、滤波、IHDR/IDAT/IEND 语义）全部由本模块自行实现。

解码为流式：解压按行推进，像素缓冲只保留“当前行 + 上一行”，
不随图像高度增长。只有完整校验到 IEND（含全部 CRC、解压长度与
尺寸核对）之后，调用方才算拿到可信结果。
"""

import struct
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# 防御性上限（避免解压炸弹），对印前版样足够大
MAX_DIMENSION = 100_000
MAX_PIXELS = 100_000_000

__all__ = [
    "PNGError",
    "PNGImage",
    "StreamingPNGWriter",
    "encode_png",
    "PNG_SIGNATURE",
]


class PNGError(Exception):
    """PNG 校验/解码错误。消息中已包含哪张图、出错位置（偏移/块/行）。"""


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _unfilter(ftype, row, prev):
    """就地反滤波。row 为 bytearray（本行），prev 为已还原的上一行。"""
    if ftype == 0:  # None
        return
    n = len(row)
    if ftype == 1:  # Sub（灰度 8 位 bpp=1）
        for i in range(1, n):
            row[i] = (row[i] + row[i - 1]) & 0xFF
    elif ftype == 2:  # Up
        for i in range(n):
            row[i] = (row[i] + prev[i]) & 0xFF
    elif ftype == 3:  # Average
        for i in range(n):
            a = row[i - 1] if i else 0
            row[i] = (row[i] + ((a + prev[i]) >> 1)) & 0xFF
    elif ftype == 4:  # Paeth
        for i in range(n):
            a = row[i - 1] if i else 0
            c = prev[i - 1] if i else 0
            row[i] = (row[i] + _paeth(a, prev[i], c)) & 0xFF
    else:
        raise ValueError(ftype)


def _filter_row(ftype, row, prev):
    """编码侧滤波（与 _unfilter 互逆）。"""
    if ftype == 0:
        return row
    out = bytearray(len(row))
    if ftype == 1:
        for i, x in enumerate(row):
            out[i] = (x - (row[i - 1] if i else 0)) & 0xFF
    elif ftype == 2:
        for i, x in enumerate(row):
            out[i] = (x - prev[i]) & 0xFF
    elif ftype == 3:
        for i, x in enumerate(row):
            a = row[i - 1] if i else 0
            out[i] = (x - ((a + prev[i]) >> 1)) & 0xFF
    elif ftype == 4:
        for i, x in enumerate(row):
            a = row[i - 1] if i else 0
            c = prev[i - 1] if i else 0
            out[i] = (x - _paeth(a, prev[i], c)) & 0xFF
    else:
        raise ValueError(f"非法滤波类型 {ftype}")
    return bytes(out)


def _pack_chunk(ctype, payload):
    crc = zlib.crc32(payload, zlib.crc32(ctype)) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)


class PNGImage:
    """一张待解码的 PNG。构造时校验签名与 IHDR；rows() 返回行生成器，
    生成器耗尽时即完成到 IEND 的全部校验。"""

    def __init__(self, data, label=""):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("PNG 数据应为字节串")
        self._data = bytes(data)
        self._label = label
        self.width = 0
        self.height = 0
        self._chunks_pos = self._read_header()

    # ---- 内部工具 ----

    def _err(self, msg, offset):
        where = f"（文件偏移 0x{offset:X}）" if offset is not None else ""
        return PNGError(f"{self._label}{msg}{where}")

    @staticmethod
    def _cname(ctype):
        try:
            s = ctype.decode("ascii")
        except UnicodeDecodeError:
            return "0x" + ctype.hex()
        return s if s.isprintable() else "0x" + ctype.hex()

    def _read_chunk(self, pos):
        """读取并校验一个块，返回 (类型, 数据, 下一块偏移)。CRC 在此校验。"""
        data = self._data
        if pos + 8 > len(data):
            raise self._err(
                f"文件截断：偏移 0x{pos:X} 处需要 8 字节块头，"
                f"文件仅剩 {len(data) - pos} 字节（缺少后续块或 IEND）",
                pos,
            )
        (length,) = struct.unpack_from(">I", data, pos)
        ctype = bytes(data[pos + 4 : pos + 8])
        end = pos + 12 + length
        if end > len(data):
            raise self._err(
                f"文件截断：{self._cname(ctype)} 块声明数据 {length} 字节，"
                f"但文件自该块起仅剩 {len(data) - pos} 字节",
                pos,
            )
        payload = data[pos + 8 : pos + 8 + length]
        (crc_file,) = struct.unpack_from(">I", data, pos + 8 + length)
        crc_calc = zlib.crc32(payload, zlib.crc32(ctype)) & 0xFFFFFFFF
        if crc_calc != crc_file:
            raise self._err(
                f"CRC 校验失败：{self._cname(ctype)} 块（块起始偏移 0x{pos:X}），"
                f"文件记录 0x{crc_file:08X}，实算 0x{crc_calc:08X}",
                pos + 8 + length,
            )
        return ctype, payload, end

    def _read_header(self):
        data = self._data
        if len(data) < 8:
            raise self._err(
                f"文件截断：仅 {len(data)} 字节，不足 PNG 签名所需的 8 字节", 0
            )
        if data[:8] != PNG_SIGNATURE:
            raise self._err("签名错误：文件头不是有效的 PNG 签名", 0)
        ctype, payload, pos = self._read_chunk(8)
        if ctype != b"IHDR":
            raise self._err(
                f"第一个块应为 IHDR，实际为 {self._cname(ctype)}", 8
            )
        if len(payload) != 13:
            raise self._err(
                f"IHDR 长度应为 13 字节，实际 {len(payload)} 字节", 8
            )
        (
            self.width,
            self.height,
            bit_depth,
            color_type,
            compression,
            filter_method,
            interlace,
        ) = struct.unpack(">IIBBBBB", payload)
        if self.width == 0 or self.height == 0:
            raise self._err(f"IHDR 尺寸非法：{self.width}×{self.height}", 8)
        if (
            self.width > MAX_DIMENSION
            or self.height > MAX_DIMENSION
            or self.width * self.height > MAX_PIXELS
        ):
            raise self._err(
                f"图像尺寸 {self.width}×{self.height} 超出工具限制"
                f"（单边≤{MAX_DIMENSION}，总像素≤{MAX_PIXELS}）",
                8,
            )
        if bit_depth != 8:
            raise self._err(f"位深度应为 8，实际为 {bit_depth}", 8)
        if color_type != 0:
            raise self._err(
                f"颜色类型应为 0（灰度），实际为 {color_type}", 8
            )
        if compression != 0:
            raise self._err(f"压缩方式应为 0，实际为 {compression}", 8)
        if filter_method != 0:
            raise self._err(f"滤波方式应为 0，实际为 {filter_method}", 8)
        if interlace != 0:
            raise self._err(
                f"要求非隔行扫描（interlace=0），实际 interlace={interlace}", 8
            )
        return pos

    # ---- 行迭代 ----

    def rows(self):
        """逐行产出像素（bytes，长度=width）。耗尽即校验到文件末尾。"""
        return self._iter_rows()

    def _iter_rows(self):
        stride = self.width + 1  # 滤波字节 + 一行像素
        buf = bytearray()  # 不足一行的解压残留，有界（O(宽)）
        prev = bytearray(self.width)  # 上一行（首行为全零）
        rows_left = self.height
        decomp = zlib.decompressobj()
        stream_done = False
        pos = self._chunks_pos
        while True:
            ctype, payload, pos = self._read_chunk(pos)
            chunk_off = pos - 12 - len(payload)
            if ctype == b"IDAT":
                if stream_done:
                    if payload:
                        raise self._err(
                            "解压长度与尺寸不符：zlib 流已结束，"
                            "IDAT 中仍有多余数据",
                            chunk_off,
                        )
                    continue
                feed = payload
                while feed:
                    try:
                        # max_length 限制单次产出，解压缓冲不随图高增长
                        out = decomp.decompress(feed, stride * 4)
                    except zlib.error as e:
                        raise self._err(f"zlib 解压失败：{e}", chunk_off) from e
                    buf += out
                    if decomp.eof:
                        stream_done = True
                        if decomp.unused_data:
                            raise self._err(
                                "解压长度与尺寸不符：zlib 流结束后存在多余数据",
                                chunk_off,
                            )
                        feed = b""
                    else:
                        feed = decomp.unconsumed_tail
                    while rows_left and len(buf) >= stride:
                        ftype = buf[0]
                        row = bytearray(buf[1:stride])
                        del buf[:stride]
                        row_no = self.height - rows_left
                        if ftype > 4:
                            raise self._err(
                                f"第 {row_no} 行滤波类型 {ftype} 非法（应为 0~4）",
                                chunk_off,
                            )
                        _unfilter(ftype, row, prev)
                        prev = row
                        rows_left -= 1
                        yield bytes(row)
            elif ctype == b"IEND":
                if payload:
                    raise self._err("IEND 块不应携带数据", chunk_off)
                if rows_left:
                    raise self._err(
                        f"解压长度与尺寸不符：按 {self.width}×{self.height} 还差 "
                        f"{rows_left} 行数据",
                        chunk_off,
                    )
                if not stream_done:
                    raise self._err(
                        "解压数据不完整：zlib 流未正常结束（文件可能被截断）",
                        chunk_off,
                    )
                if buf:
                    raise self._err(
                        f"解压长度与尺寸不符：zlib 流结束后残留 {len(buf)} "
                        "字节不足一行的数据",
                        chunk_off,
                    )
                if pos != len(self._data):
                    raise self._err(
                        f"IEND 之后存在 {len(self._data) - pos} 字节多余数据", pos
                    )
                return
            elif ctype == b"IHDR":
                raise self._err("出现重复的 IHDR 块", chunk_off)
            elif ctype == b"tRNS":
                raise self._err(
                    "包含 tRNS 透明信息块，不符合“不透明”要求", chunk_off
                )
            elif 0x41 <= ctype[0] <= 0x5A:
                raise self._err(
                    f"遇到无法识别的关键块 {self._cname(ctype)}，无法安全忽略",
                    chunk_off,
                )
            # 其余辅助块：CRC 已校验，内容与本工具无关，忽略


class StreamingPNGWriter:
    """流式 PNG 编码器（8 位灰度、滤波 0）。

    每行立即压缩，压缩数据攒够 64KB 即写出一个 IDAT，
    内存占用有界，不随图高增长。
    """

    FLUSH_THRESHOLD = 65536

    def __init__(self, width, height, fileobj, level=6):
        self.width = width
        self.height = height
        self._f = fileobj
        self._co = zlib.compressobj(level)
        self._pending = bytearray()
        self._rows = 0
        fileobj.write(PNG_SIGNATURE)
        self._write_chunk(
            b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
        )

    def _write_chunk(self, ctype, payload):
        self._f.write(_pack_chunk(ctype, payload))

    def write_row(self, row):
        if len(row) != self.width:
            raise ValueError(f"行宽应为 {self.width}，实际 {len(row)}")
        if self._rows >= self.height:
            raise ValueError("写入行数超出 IHDR 声明的高度")
        self._pending += self._co.compress(b"\x00" + bytes(row))
        self._rows += 1
        while len(self._pending) >= self.FLUSH_THRESHOLD:
            self._write_chunk(b"IDAT", bytes(self._pending[: self.FLUSH_THRESHOLD]))
            del self._pending[: self.FLUSH_THRESHOLD]

    def finish(self):
        if self._rows != self.height:
            raise ValueError(f"行数不足：{self._rows}/{self.height}")
        self._pending += self._co.flush()
        while self._pending:
            self._write_chunk(b"IDAT", bytes(self._pending[: self.FLUSH_THRESHOLD]))
            del self._pending[: self.FLUSH_THRESHOLD]
        self._write_chunk(b"IEND", b"")


def encode_png(width, height, rows, filter_types=None, level=6, idat_chunk_size=None):
    """把行序列编码为完整 PNG 字节串（供样例与测试使用）。

    filter_types: 每行滤波类型序列，循环取用；缺省全 0。
    idat_chunk_size: IDAT 分块大小；缺省单个 IDAT。
    """
    raw = bytearray()
    prev = bytes(width)
    count = 0
    for i, row in enumerate(rows):
        row = bytes(row)
        if len(row) != width:
            raise ValueError(f"第 {i} 行宽度应为 {width}，实际 {len(row)}")
        ft = filter_types[i % len(filter_types)] if filter_types else 0
        raw.append(ft)
        raw += _filter_row(ft, row, prev)
        prev = row
        count += 1
    if count != height:
        raise ValueError(f"行数 {count} 与高度 {height} 不符")
    comp = zlib.compress(bytes(raw), level)
    out = bytearray(PNG_SIGNATURE)
    out += _pack_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
    if idat_chunk_size and idat_chunk_size > 0:
        for j in range(0, len(comp), idat_chunk_size):
            out += _pack_chunk(b"IDAT", comp[j : j + idat_chunk_size])
    else:
        out += _pack_chunk(b"IDAT", comp)
    out += _pack_chunk(b"IEND", b"")
    return bytes(out)
