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
- **真正的流式解码（修复 128 MiB 限额下的 500）**：
  - 解码器直接消费**二进制文件对象（上传流）**，按 64KiB 增量读取每个块，
    **从不把整个 IDAT 读进内存、也不做整块切片拷贝**；CRC 随读随算。
    因此单个 IDAT 即使有十几 MiB，解码侧驻留数据始终 ≤ 64KiB，
    **内存占用与 IDAT 大小无关**。
  - Flask 层把上传流（`f1.stream`/`f2.stream`）直接交给比对器，
    不再 `read()` 整份文件，两份上传数据不驻留内存。
  - 解压用 `decompressobj.decompress(data, max_length)` 限量产出，
    逐行反滤波、逐行比对、差异图逐行编码写出。任一时刻只保留当前行与上一行，
    **像素缓冲为 O(宽)，不随图高增长**。
  - 旧实现把整个 IDAT 切片喂给 zlib 且先 `read()` 两份上传，在 128 MiB
    地址空间（`RLIMIT_AS`）下对两张约 16 MiB 单 IDAT 大图会抛
    `MemoryError` → 网页 500；拆成多个小 IDAT 才侥幸通过。现两种分块均可正常比对。
- **先校验，后出结果**：两个行迭代器都耗尽（即两张图都完整校验到 IEND，
  含全部 CRC 与“解压长度 == 高×(1+宽)”核对）后，页面才显示差异像素数与下载入口。
- **错误定位**：签名错误、CRC 失败、文件截断、解压长度与尺寸不符等，
  报错均指明是哪张图（图1/图2）、文件偏移、相关块名；本次不给差异结果，
  半成品文件立即删除，服务无状态，下一组照常比对。
- 差异图临时文件默认保留 1 小时后自动清理（容器内路径见 compose 的 `PNGDIFF_DIR`）。

## 样例（`samples/`，首页可直接下载）

小版样（480×360，快速演示）：

| 文件 | 说明 |
| --- | --- |
| `sampleA.png` | 基准图（滤波 0、单 IDAT） |
| `sampleB.png` | 与 A 像素完全相同；每行轮换 5 种滤波、level 9、IDAT 切成 11 字节小块 → 应得 **0** 处差异 |
| `sampleC.png` | 与 A 仅 (271,183) 一个像素不同 → 应得 **1** 处差异 |
| `sampleD_truncated.png` | A 的尾部截断版（缺 IEND 与部分 IDAT）→ 应报截断错误并指出图与偏移 |

大版样（2048×8192，复现/验证 128 MiB 限额场景；用前本地生成，不入库）：

```bash
python3 -m samples.make_plate_samples
```

| 文件 | 说明 |
| --- | --- |
| `plate_base_single_idat.png` / `plate_base_split_idat.png` | 同一基准像素，分别为**单个 ~14MiB IDAT** 与 **64KiB 多 IDAT** |
| `plate_single_idat.png` / `plate_split_idat.png` | 同一组 5 处改动像素的两种分块版本 |
| `plate_crc_bad.png` | 尾部最后一个 IDAT 的 CRC 被改坏（应报 CRC 错误、图号与偏移） |
| `plate_truncated.png` | 尾部截断（应报截断、图号与偏移） |

重新生成小样例：`python3 -m samples.make_samples`

## 实测（128 MiB 地址空间，`ulimit -v 131072`）

对 2048×8192、单 IDAT ≈ 14 MiB 的一对版样，流式输入：

| 场景 | 进程峰值 RSS | 纯比对耗时 | 结果 |
| --- | --- | --- | --- |
| 单 IDAT vs 单 IDAT | ~9.4 MiB | ~0.23 s | 差异 5，HTTP 200 |
| 多 IDAT vs 多 IDAT | ~9.4 MiB | ~0.23 s | 差异 5，HTTP 200 |
| 交叉分块 | ~9.4 MiB | ~0.23 s | 差异 5，HTTP 200 |

- 两种分块产出的差异图**字节完全一致**（md5 相同），回读仅 5 个白像素（255），
  坐标与实际改动一致，未改动处全黑。
- gunicorn worker（含 Flask 框架）处理上述请求时 VmPeak ≈ 110 MiB、
  RSS 峰值 ≈ 31 MiB，无 500；4 并发同样全部成功。
- 对照：**修复前**的原始实现在同一限额下抛 `MemoryError` → **HTTP 500**
  （独立脚本峰值约 105 MiB，叠加 worker 后越界）。
- 复现/测量脚本：`python3 -I tools/measure_compare.py <图1> <图2> <输出>`
  （脚本启动即设置 128 MiB `RLIMIT_AS`）。

## 测试

```bash
python -m unittest tests.test_pngdiff -v
```

覆盖：全滤波往返、签名/CRC/截断/解压长度不符的报错定位、同图异编码 0 差异、
单像素改动的差异图回读、像素缓冲有界（tracemalloc 峰值对比）、
**文件流解码且峰值与 IDAT 大小无关**、**两种分块差异图字节一致**、
尾部 CRC/截断精确定位、Web 全流程（含出错后下一组照常比对）。

## 限制

- 单边上限 100000 px，总像素上限 1 亿（防御解压炸弹）。
- 上传合计上限 128 MB。
- 仅支持 8 位灰度；彩色/隔行/带 tRNS 的 PNG 会被拒绝并说明原因。
- 本仓库沙箱内无容器运行时，`docker compose` 配置（含 `mem_limit: 128m`）
  已通过 YAML/构建文件核对；上述内存与耗时数据在等效的 `ulimit -v 131072`
  限额下用 gunicorn 实测得到。
