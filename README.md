# 版样差异比对（印前）

上传两次导出的版样 PNG，逐像素比对，输出差异像素数与黑白差异图（白色标出改动）。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

本地开发（Python 3.11+）：

```bash
pip install -r requirements.txt
python -m app.main          # 或 flask --app app.main run
```

## 输入要求

两张**同尺寸、不透明、8 位、非隔行**的灰度 PNG（颜色类型 0，无 tRNS）。
滤波方式或 IDAT 分块不同不影响结果——先各自解码成像素再比对，像素一致即视为相同。

## 关键设计

- **自实现 PNG 编解码**（`app/pngcodec.py`）：签名、块结构、CRC（`zlib.crc32`）、
  5 种行滤波、IHDR/IDAT/IEND 语义全部自行解析；压缩/解压用 `zlib`。
- **流式解码比对**：解压用 `decompressobj.decompress(data, max_length)` 限量产出，
  逐行反滤波、逐行比对、差异图逐行编码写出。任一时刻只保留当前行与上一行，
  **像素缓冲为 O(宽)，不随图高增长**（实测见下）。
- **先校验，后出结果**：两个行迭代器都耗尽（即两张图都完整校验到 IEND，
  含全部 CRC 与“解压长度 == 高×(1+宽)”核对）后，页面才显示差异像素数与下载入口。
- **错误定位**：签名错误、CRC 失败、文件截断、解压长度与尺寸不符等，
  报错均指明是哪张图（图1/图2）、文件偏移、相关块名；本次不给差异结果，
  服务无状态，下一组照常比对。
- 差异图临时文件默认保留 1 小时后自动清理。

## 样例（`samples/`，首页可直接下载）

| 文件 | 说明 |
| --- | --- |
| `sampleA.png` | 基准图（滤波 0、单 IDAT） |
| `sampleB.png` | 与 A 像素完全相同；每行轮换 5 种滤波、level 9、IDAT 切成 11 字节小块 → 应得 **0** 处差异 |
| `sampleC.png` | 与 A 仅 (271,183) 一个像素不同 → 应得 **1** 处差异 |
| `sampleD_truncated.png` | A 的尾部截断版（缺 IEND 与部分 IDAT）→ 应报截断错误并指出图与偏移 |

重新生成：`python -m samples.make_samples`

## 测试

```bash
python -m unittest tests.test_pngdiff -v
```

覆盖：全滤波往返、签名/CRC/截断/解压长度不符的报错定位、同图异编码 0 差异、
单像素改动的差异图回读、像素缓冲有界（tracemalloc 峰值对比）、Web 全流程
（含出错后下一组照常比对）。

## 限制

- 单边上限 100000 px，总像素上限 1 亿（防御解压炸弹）。
- 上传合计上限 128 MB。
- 仅支持 8 位灰度；彩色/隔行/带 tRNS 的 PNG 会被拒绝并说明原因。
