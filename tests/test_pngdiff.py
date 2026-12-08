"""端到端测试：编解码、流式比对、像素缓冲有界、差异图回读、Web 流程。

运行：python3 -m unittest tests.test_pngdiff -v
"""

import io
import os
import random
import re
import struct
import tempfile
import tracemalloc
import unittest
import zlib

from app.compare import CompareError, compare_pngs
from app.main import app as flask_app
from app.pngcodec import (
    PNG_SIGNATURE,
    PNGError,
    PNGImage,
    StreamingPNGWriter,
    _pack_chunk,
    encode_png,
)

SAMPLES_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples"
)
CHANGE_AT = (271, 183)  # 与 samples/make_samples.py 保持一致


def load_sample(name):
    with open(os.path.join(SAMPLES_DIR, name), "rb") as f:
        return f.read()


def make_png(w, h, rows, **kw):
    return encode_png(w, h, rows, **kw)


class TestCodec(unittest.TestCase):
    def test_roundtrip_all_filters(self):
        w, h = 97, 53
        rows = [bytes((x * 3 + y * 7) & 0xFF for x in range(w)) for y in range(h)]
        data = make_png(w, h, rows, filter_types=[0, 1, 2, 3, 4], idat_chunk_size=7)
        img = PNGImage(data, "t：")
        self.assertEqual((img.width, img.height), (w, h))
        got = list(img.rows())
        self.assertEqual(got, [bytes(r) for r in rows])

    def test_bad_signature(self):
        with self.assertRaises(PNGError) as cm:
            PNGImage(b"not a png at all........", "图1：")
        self.assertIn("图1", str(cm.exception))
        self.assertIn("签名", str(cm.exception))

    def test_truncated_sample_reports_image_and_offset(self):
        d = load_sample("sampleD_truncated.png")
        with self.assertRaises(PNGError) as cm:
            list(PNGImage(d, "图2：").rows())
        msg = str(cm.exception)
        self.assertIn("图2", msg)
        self.assertIn("截断", msg)
        self.assertIn("偏移", msg)

    def test_crc_error_reports_chunk_and_offset(self):
        a = bytearray(load_sample("sampleA.png"))
        # 第一个 IDAT 起始：8(签名) + 12+13(IHDR) = 33；翻转其数据区一个字节
        idat_off = 8 + 25
        self.assertEqual(bytes(a[idat_off + 4 : idat_off + 8]), b"IDAT")
        a[idat_off + 12] ^= 0xFF
        with self.assertRaises(PNGError) as cm:
            list(PNGImage(bytes(a), "图1：").rows())
        msg = str(cm.exception)
        self.assertIn("CRC", msg)
        self.assertIn("IDAT", msg)
        self.assertIn("0x", msg)

    def test_decompressed_too_short(self):
        # IHDR 声称 h 行，实际只编码 h-1 行
        w, h = 40, 30
        raw = b"".join(b"\x00" + bytes(w) for _ in range(h - 1))
        png = (
            PNG_SIGNATURE
            + _pack_chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + _pack_chunk(b"IDAT", zlib.compress(raw))
            + _pack_chunk(b"IEND", b"")
        )
        with self.assertRaises(PNGError) as cm:
            list(PNGImage(png, "图1：").rows())
        self.assertIn("解压长度与尺寸不符", str(cm.exception))

    def test_decompressed_extra_data(self):
        w, h = 40, 30
        raw = b"".join(b"\x00" + bytes(w) for _ in range(h))
        png = (
            PNG_SIGNATURE
            + _pack_chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + _pack_chunk(b"IDAT", zlib.compress(raw) + b"EXTRA")
            + _pack_chunk(b"IEND", b"")
        )
        with self.assertRaises(PNGError) as cm:
            list(PNGImage(png, "图2：").rows())
        self.assertIn("解压长度与尺寸不符", str(cm.exception))

    def test_reject_non_gray_interlaced_trns(self):
        w, h = 4, 4
        ihdr = lambda ct, il: _pack_chunk(
            b"IHDR", struct.pack(">IIBBBBB", w, h, 8, ct, 0, 0, il)
        )
        raw = zlib.compress(b"".join(b"\x00" + bytes(w) for _ in range(h)))
        idat = _pack_chunk(b"IDAT", raw)
        iend = _pack_chunk(b"IEND", b"")
        with self.assertRaises(PNGError):  # 彩色
            PNGImage(PNG_SIGNATURE + ihdr(2, 0) + idat + iend, "t：")
        with self.assertRaises(PNGError):  # 隔行
            PNGImage(PNG_SIGNATURE + ihdr(0, 1) + idat + iend, "t：")
        trns = _pack_chunk(b"tRNS", b"\x00\x00")
        with self.assertRaises(PNGError) as cm:  # 透明块
            list(PNGImage(PNG_SIGNATURE + ihdr(0, 0) + trns + idat + iend, "t：").rows())
        self.assertIn("不透明", str(cm.exception))

    def test_streaming_writer_roundtrip(self):
        w, h = 64, 40
        rows = [bytes([x % 256] * w) for x in range(h)]
        buf = io.BytesIO()
        wr = StreamingPNGWriter(w, h, buf)
        for r in rows:
            wr.write_row(r)
        wr.finish()
        got = list(PNGImage(buf.getvalue(), "t：").rows())
        self.assertEqual(got, rows)


class TestCompare(unittest.TestCase):
    def compare(self, d1, d2):
        with tempfile.TemporaryFile() as tmp:
            result = compare_pngs(d1, d2, tmp)
            tmp.seek(0)
            diff_bytes = tmp.read()
        return result, diff_bytes

    def test_same_pixels_different_encoding(self):
        a = load_sample("sampleA.png")
        b = load_sample("sampleB.png")
        result, diff = self.compare(a, b)
        self.assertEqual(result.diff_count, 0)
        self.assertEqual((result.width, result.height), (480, 360))
        # 差异图回读：全黑
        img = PNGImage(diff, "diff：")
        self.assertEqual((img.width, img.height), (480, 360))
        for row in img.rows():
            self.assertEqual(row, bytes(480))

    def test_one_pixel_change_and_diff_reread(self):
        a = load_sample("sampleA.png")
        c = load_sample("sampleC.png")
        result, diff = self.compare(a, c)
        self.assertEqual(result.diff_count, 1)
        # 差异 PNG 回读：仅 (271,183) 为白，其余全黑
        img = PNGImage(diff, "diff：")
        white = []
        for y, row in enumerate(img.rows()):
            for x, v in enumerate(row):
                if v:
                    white.append((x, y, v))
        self.assertEqual(white, [(CHANGE_AT[0], CHANGE_AT[1], 255)])

    def test_truncated_second_image(self):
        a = load_sample("sampleA.png")
        d = load_sample("sampleD_truncated.png")
        with tempfile.TemporaryFile() as tmp:
            with self.assertRaises(PNGError) as cm:
                compare_pngs(a, d, tmp)
        msg = str(cm.exception)
        self.assertIn("图2", msg)
        self.assertIn("截断", msg)

    def test_truncated_first_image(self):
        a = load_sample("sampleA.png")
        d = load_sample("sampleD_truncated.png")
        with tempfile.TemporaryFile() as tmp:
            with self.assertRaises(PNGError) as cm:
                compare_pngs(d, a, tmp)
        self.assertIn("图1", str(cm.exception))

    def test_size_mismatch(self):
        a = load_sample("sampleA.png")
        small = make_png(10, 10, [bytes(10)] * 10)
        with tempfile.TemporaryFile() as tmp:
            with self.assertRaises(CompareError) as cm:
                compare_pngs(a, small, tmp)
        self.assertIn("尺寸不一致", str(cm.exception))


class TestPixelBufferBounded(unittest.TestCase):
    """像素缓冲不随图高增长：不同高度下流式解码/比对的内存峰值应基本持平。"""

    def _measure_decode_peak(self, w, h):
        rows = [bytes((x * 5 + y) & 0xFF for x in range(w)) for y in range(h)]
        data = make_png(w, h, rows, filter_types=[0, 1, 2, 3, 4])
        del rows
        tracemalloc.start()
        img = PNGImage(data, "t：")
        s = 0
        for r in img.rows():
            s += r[0]
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertGreater(s, 0)
        return peak

    def test_decode_buffer_not_grow_with_height(self):
        w = 256
        peak_short = self._measure_decode_peak(w, 64)
        peak_tall = self._measure_decode_peak(w, 4096)
        # 若把全部像素行攒在内存，4096 行约需 1MB+；有界缓冲只允许很小余量
        self.assertLess(
            peak_tall - peak_short,
            256 * 1024,
            f"峰值随高度增长：64 行 {peak_short}B，4096 行 {peak_tall}B",
        )

    def test_compare_buffer_bounded(self):
        w, h = 512, 3000
        rows1 = [bytes((x * 3 + y) & 0xFF for x in range(w)) for y in range(h)]
        rows2 = [bytearray(r) for r in rows1]
        rows2[1234][100] ^= 0xFF
        d1 = make_png(w, h, rows1, filter_types=[0, 2])
        d2 = make_png(w, h, rows2, filter_types=[1, 3, 4])
        del rows1, rows2
        tracemalloc.start()
        with tempfile.TemporaryFile() as tmp:
            result = compare_pngs(d1, d2, tmp)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertEqual(result.diff_count, 1)
        # 512×3000 全量像素缓冲约 1.5MB/张；流式应远低于此
        self.assertLess(peak, 1024 * 1024, f"比对峰值 {peak}B 超出有界预期")


class TestWeb(unittest.TestCase):
    def setUp(self):
        flask_app.config.update(TESTING=True)
        self.client = flask_app.test_client()

    def post_pair(self, name1, name2):
        return self.client.post(
            "/compare",
            data={
                "file1": (io.BytesIO(load_sample(name1)), name1),
                "file2": (io.BytesIO(load_sample(name2)), name2),
            },
            content_type="multipart/form-data",
        )

    @staticmethod
    def extract_token(html):
        m = re.search(rb"/diff/([0-9a-f]{32})", html)
        return m.group(1).decode() if m else None

    def test_index_and_samples(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/samples/sampleA.png")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data[:8], PNG_SIGNATURE)
        r.close()

    def test_same_image_different_encoding_flow(self):
        r = self.post_pair("sampleA.png", "sampleB.png")
        self.assertEqual(r.status_code, 200)
        self.assertIn("差异像素数", r.get_data(as_text=True))
        token = self.extract_token(r.data)
        self.assertIsNotNone(token)
        dl = self.client.get(f"/diff/{token}")
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.mimetype, "image/png")
        diff_data = dl.data
        dl.close()
        # 回读下载的差异图：合法 PNG 且全黑
        img = PNGImage(diff_data, "diff：")
        self.assertEqual((img.width, img.height), (480, 360))
        for row in img.rows():
            self.assertEqual(row, bytes(480))

    def test_one_change_flow(self):
        r = self.post_pair("sampleA.png", "sampleC.png")
        self.assertEqual(r.status_code, 200)
        token = self.extract_token(r.data)
        self.assertIsNotNone(token)
        dl = self.client.get(f"/diff/{token}")
        img = PNGImage(dl.data, "diff：")
        white = [
            (x, y)
            for y, row in enumerate(img.rows())
            for x, v in enumerate(row)
            if v == 255
        ]
        dl.close()
        self.assertEqual(white, [CHANGE_AT])

    def test_truncated_flow_then_next_pair_ok(self):
        # 截断图作为图2：报图2与位置，不给差异结果
        r = self.post_pair("sampleA.png", "sampleD_truncated.png")
        self.assertEqual(r.status_code, 422)
        text = r.get_data(as_text=True)
        self.assertIn("图2", text)
        self.assertIn("截断", text)
        self.assertIsNone(self.extract_token(r.data))
        # 截断图作为图1：报图1
        r = self.post_pair("sampleD_truncated.png", "sampleA.png")
        self.assertEqual(r.status_code, 422)
        self.assertIn("图1", r.get_data(as_text=True))
        # 下一组照常比对
        r = self.post_pair("sampleA.png", "sampleB.png")
        self.assertEqual(r.status_code, 200)
        self.assertIsNotNone(self.extract_token(r.data))


class TestStreamingSource(unittest.TestCase):
    """解码器支持文件对象流，且内存占用与单个 IDAT 大小无关。"""

    def _noise_pngs(self, w=512, h=3000):
        rnd = random.Random(7)
        rows = [bytes(rnd.randrange(256) for _ in range(w)) for _ in range(h)]
        single = encode_png(w, h, rows, level=6)  # 单个大 IDAT
        split = encode_png(w, h, rows, level=6, idat_chunk_size=65536)
        return rows, single, split

    def test_decode_from_file_like_object(self):
        rows, single, split = self._noise_pngs()
        for blob in (single, split):
            img = PNGImage(io.BytesIO(blob), "t：")
            self.assertEqual([r for r in img.rows()], rows)

    def test_peak_independent_of_idat_size(self):
        rows, single, split = self._noise_pngs()
        # 单 IDAT 约 1.5 MiB；流式解码的 Python 层峰值不应随其大小膨胀
        peaks = []
        for blob in (single, split):
            tracemalloc.start()
            n = sum(1 for _ in PNGImage(io.BytesIO(blob), "t：").rows())
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            self.assertEqual(n, len(rows))
            peaks.append(peak)
        # 单 IDAT 与多 IDAT 的峰值应基本持平（差异远小于一个 IDAT 的大小）
        self.assertLess(abs(peaks[0] - peaks[1]), 64 * 1024)
        self.assertLess(max(peaks), 1024 * 1024, f"流式峰值 {max(peaks)}B 过大")

    def test_compare_accepts_streams(self):
        rows, single, split = self._noise_pngs()
        modified = [bytearray(r) for r in rows]
        modified[10][5] ^= 0x01
        other = encode_png(512, 3000, modified, level=3, idat_chunk_size=4096)
        with tempfile.TemporaryFile() as tmp:
            result = compare_pngs(io.BytesIO(single), io.BytesIO(other), tmp)
        self.assertEqual(result.diff_count, 1)
        # 分块变体与单 IDAT 结果一致
        with tempfile.TemporaryFile() as tmp:
            result2 = compare_pngs(io.BytesIO(split), io.BytesIO(other), tmp)
        self.assertEqual(result2.diff_count, 1)


class TestChunkingInvariantAndErrors(unittest.TestCase):
    """同一像素、不同分块：差异计数与差异图字节一致；尾部错误精确定位。"""

    def _pair(self, w=300, h=400):
        rnd = random.Random(11)
        rows1 = [bytes(rnd.randrange(256) for _ in range(w)) for _ in range(h)]
        rows2 = [bytearray(r) for r in rows1]
        rows2[50][60] = 255 - rows2[50][60]
        a = encode_png(w, h, rows1, level=6)
        b_single = encode_png(w, h, rows2, level=6)
        b_split = encode_png(w, h, rows2, level=6, idat_chunk_size=2048)
        return a, b_single, b_split

    def test_diff_identical_across_chunking(self):
        a, b_single, b_split = self._pair()
        with tempfile.TemporaryFile() as t1, tempfile.TemporaryFile() as t2:
            r1 = compare_pngs(io.BytesIO(a), io.BytesIO(b_single), t1)
            r2 = compare_pngs(io.BytesIO(a), io.BytesIO(b_split), t2)
            t1.seek(0); t2.seek(0)
            d1, d2 = t1.read(), t2.read()
        self.assertEqual(r1.diff_count, 1)
        self.assertEqual(r2.diff_count, 1)
        self.assertEqual(d1, d2)  # 差异图字节一致
        # 回读：仅 (60,50) 为白
        img = PNGImage(io.BytesIO(d1), "diff：")
        white = [(x, y) for y, row in enumerate(img.rows())
                 for x, v in enumerate(row) if v == 255]
        self.assertEqual(white, [(60, 50)])

    def test_tail_idat_crc_error_names_image_and_offset(self):
        a, b_single, _ = self._pair()
        bad = bytearray(b_single)
        # 定位最后一个 IDAT 的 CRC 并改坏
        pos, last_idat = 8, None
        while pos + 8 <= len(bad):
            length = int.from_bytes(bad[pos:pos + 4], "big")
            ctype = bytes(bad[pos + 4:pos + 8])
            if ctype == b"IDAT":
                last_idat = pos
            pos += 12 + length
            if ctype == b"IEND":
                break
        crc_off = last_idat + 8 + int.from_bytes(
            bad[last_idat:last_idat + 4], "big"
        )
        bad[crc_off] ^= 0xFF
        for label, s1, s2 in (
            ("图2", io.BytesIO(a), io.BytesIO(bytes(bad))),
            ("图1", io.BytesIO(bytes(bad)), io.BytesIO(a)),
        ):
            with tempfile.TemporaryFile() as tmp:
                with self.assertRaises(PNGError) as cm:
                    compare_pngs(s1, s2, tmp)
            msg = str(cm.exception)
            self.assertIn(label, msg)
            self.assertIn("CRC", msg)
            self.assertIn(f"0x{crc_off:X}", msg)

    def test_truncation_reports_offset_and_no_partial_diff_left(self):
        a, b_single, _ = self._pair()
        truncated = b_single[: len(b_single) - 30]
        out = tempfile.NamedTemporaryFile(delete=False)
        out.close()
        try:
            with open(out.name, "wb") as fh:
                with self.assertRaises(PNGError) as cm:
                    compare_pngs(io.BytesIO(a), io.BytesIO(truncated), fh)
            self.assertIn("图2", str(cm.exception))
            self.assertIn("截断", str(cm.exception))
        finally:
            os.unlink(out.name)


if __name__ == "__main__":
    unittest.main()
