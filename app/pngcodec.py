"""自实现的 PNG 编解码器。

仅支持本工具需要的格式：8 位、灰度（颜色类型 0）、非隔行、不透明。
压缩/解压使用 zlib（PNG 标准规定的 DEFLATE），其余结构（签名、块、
CRC、滤波、IHDR/IDAT/IEND 语义）全部由本模块自行实现。

解码为流式：

- 输入既可以是字节串，也可以是任意二进制文件对象（如上传流），
  块按 64KiB 增量读取，**不会把整个 IDAT 读进内存**，因此单个
  IDAT 即使有十几 MiB，解码侧占用也与 IDAT 大小无关；
- 解压按行推进，像素缓冲只保留“当前行 + 上一行”，不随图像高度增长；
- CRC 随读随算，只有完整校验到 IEND（含全部 CRC、解压长度与
  尺寸核对）之后，调用方才算拿到可信结果。
"""

import io
import struct
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# 防御性上限（避免解压炸弹），对印前版样足够大
MAX_DIMENSION = 100_000
MAX_PIXELS = 100_000_000

# 单次读取/喂给 zlib 的最大块：有界小缓冲，与 IDAT 总大小无关
READ_CHUNK = 64 * 1024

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
    """一张待解码的 PNG。

    source 可以是 bytes/bytearray/memoryview，也可以是任意二进制
    文件对象（需支持 read/tell，如上传用的 SpooledTemporaryFile）。
    构造时校验签名与 IHDR；rows() 返回行生成器，生成器耗尽时即
    完成到 IEND 的全部校验。整个过程不缓存完整 IDAT 数据。
    """

    def __init__(self, source, label=""):
        if isinstance(source, (bytes, bytearray, memoryview)):
            # BytesIO 只持有引用，不复制底层字节
            self._f = io.BytesIO(bytes(source))
        elif hasattr(source, "read") and hasattr(source, "tell"):
            self._f = source
        else:
            raise TypeError("PNG 输入应为字节串或二进制文件对象")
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

    def _read_exact(self, n):
        """恰好读 n 字节；不足即截断，报错偏移为当前文件位置。"""
        chunks = []
        got = 0
        while got < n:
            part = self._f.read(min(READ_CHUNK, n - got))
            if not part:
                off = self._f.tell()
                raise self._err(
                    f"文件截断：偏移 0x{off:X} 处还需 {n - got} 字节，"
                    "但文件已结束（缺少后续块或 IEND）",
                    off,
                )
            chunks.append(part)
            got += len(part)
        return b"".join(chunks) if len(chunks) > 1 else chunks[0]

    def _read_chunk_header(self):
        """读取块头（8 字节），返回 (类型, 声明长度, 块起始偏移)。"""
        pos = self._f.tell()
        head = self._read_exact(8)
        (length,) = struct.unpack_from(">I", head, 0)
        ctype = bytes(head[4:8])
        return ctype, length, pos

    def _check_crc(self, ctype, crc_calc, crc_off):
        (crc_file,) = struct.unpack(">I", self._read_exact(4))
        if crc_calc != crc_file:
            raise self._err(
                f"CRC 校验失败：{self._cname(ctype)} 块（CRC 字段偏移 0x{crc_off:X}），"
                f"文件记录 0x{crc_file:08X}，实算 0x{crc_calc:08X}",
                crc_off,
            )

    def _read_header(self):
        sig = self._read_exact(8)
        if sig != PNG_SIGNATURE:
            raise self._err("签名错误：文件头不是有效的 PNG 签名", 0)
        ctype, length, pos = self._read_chunk_header()
        if ctype != b"IHDR":
            raise self._err(
                f"第一个块应为 IHDR，实际为 {self._cname(ctype)}", pos
            )
        if length != 13:
            raise self._err(
                f"IHDR 长度应为 13 字节，实际 {length} 字节", pos
            )
        payload = self._read_exact(length)
        crc_calc = zlib.crc32(payload, zlib.crc32(ctype)) & 0xFFFFFFFF
        self._check_crc(ctype, crc_calc, pos + 8 + length)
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
            raise self._err(f"IHDR 尺寸非法：{self.width}×{self.height}", pos)
        if (
            self.width > MAX_DIMENSION
            or self.height > MAX_DIMENSION
            or self.width * self.height > MAX_PIXELS
        ):
            raise self._err(
                f"图像尺寸 {self.width}×{self.height} 超出工具限制"
                f"（单边≤{MAX_DIMENSION}，总像素≤{MAX_PIXELS}）",
                pos,
            )
        if bit_depth != 8:
            raise self._err(f"位深度应为 8，实际为 {bit_depth}", pos)
        if color_type != 0:
            raise self._err(
                f"颜色类型应为 0（灰度），实际为 {color_type}", pos
            )
        if compression != 0:
            raise self._err(f"压缩方式应为 0，实际为 {compression}", pos)
        if filter_method != 0:
            raise self._err(f"滤波方式应为 0，实际为 {filter_method}", pos)
        if interlace != 0:
            raise self._err(
                f"要求非隔行扫描（interlace=0），实际 interlace={interlace}", pos
            )
        return self._f.tell()

    # ---- 行迭代 ----

    def rows(self):
        """逐行产出像素（bytes，长度=width）。耗尽即校验到文件末尾。"""
        return self._iter_rows()

    def _drain_rows(self, buf, prev, rows_left, chunk_off):
        """从解压缓冲中取出完整行并反滤波、产出。返回剩余行数。"""
        stride = self.width + 1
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
            yield bytes(row), prev, rows_left

    def _iter_rows(self):
        stride = self.width + 1  # 滤波字节 + 一行像素
        buf = bytearray()  # 不足一行的解压残留，有界（O(宽)）
        prev = bytearray(self.width)  # 上一行（首行为全零）
        rows_left = self.height
        decomp = zlib.decompressobj()
        stream_done = False
        while True:
            ctype, length, chunk_off = self._read_chunk_header()
            if ctype == b"IDAT":
                if stream_done and length:
                    raise self._err(
                        "解压长度与尺寸不符：zlib 流已结束，"
                        "IDAT 中仍有多余数据",
                        chunk_off,
                    )
                # 增量读取该 IDAT 的数据区，CRC 随读随算，
                # 任何时刻驻留数据不超过 READ_CHUNK。
                remaining = length
                crc_calc = zlib.crc32(ctype) & 0xFFFFFFFF
                zlib_err = None
                while remaining:
                    part = self._read_exact(min(READ_CHUNK, remaining))
                    remaining -= len(part)
                    crc_calc = zlib.crc32(part, crc_calc) & 0xFFFFFFFF
                    if stream_done or zlib_err is not None:
                        continue
                    feed = memoryview(part)
                    while feed:
                        try:
                            # max_length 限制单次产出，解压缓冲不随图高增长
                            out = decomp.decompress(feed, stride * 4)
                        except zlib.error as e:
                            # 记录但先读完整个块并核对 CRC：CRC 是对该块
                            # 数据完整性的权威判定，且能给出精确文件偏移
                            zlib_err = e
                            break
                        buf += out
                        if decomp.eof:
                            stream_done = True
                            if decomp.unused_data:
                                raise self._err(
                                    "解压长度与尺寸不符：zlib 流结束后存在多余数据",
                                    chunk_off,
                                )
                            feed = memoryview(b"")
                        else:
                            # 只可能保留本块（≤READ_CHUNK）内未消费的尾部
                            feed = decomp.unconsumed_tail
                        for row, prev, rows_left in self._drain_rows(
                            buf, prev, rows_left, chunk_off
                        ):
                            yield row
                # 先核对 CRC：CRC 错则直接判定该块损坏（优先于 zlib 报错）
                self._check_crc(ctype, crc_calc, chunk_off + 8 + length)
                if zlib_err is not None:
                    raise self._err(
                        f"zlib 解压失败：{zlib_err}", chunk_off
                    ) from zlib_err
            elif ctype == b"IEND":
                if length:
                    raise self._err("IEND 块不应携带数据", chunk_off)
                crc_calc = zlib.crc32(ctype) & 0xFFFFFFFF
                self._check_crc(ctype, crc_calc, chunk_off + 8)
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
                tail = self._f.read(1)
                if tail:
                    raise self._err(
                        f"IEND 之后存在多余数据（首字节 0x{tail[0]:02X}）",
                        self._f.tell() - 1,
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
            else:
                # 辅助块：内容与本工具无关，增量读完丢弃，但 CRC 必须校验
                remaining = length
                crc_calc = zlib.crc32(ctype) & 0xFFFFFFFF
                while remaining:
                    part = self._read_exact(min(READ_CHUNK, remaining))
                    remaining -= len(part)
                    crc_calc = zlib.crc32(part, crc_calc) & 0xFFFFFFFF
                self._check_crc(ctype, crc_calc, chunk_off + 8 + length)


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
    注意：本函数为离线工具/测试用，会把整图原始数据驻留内存；
    线上解码走 PNGImage 的流式路径，不受此限制。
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
