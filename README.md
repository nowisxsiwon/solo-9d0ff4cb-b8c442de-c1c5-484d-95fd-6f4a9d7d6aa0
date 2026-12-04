# 图片站 CPU 限额试跑台（Flask + Docker Compose）

图片站把**在线预览**和**批量缩图**放在同一个单核容器里。运维在调 CPU 限额
（cgroup `cpu.cfs_quota_us / cpu.cfs_period_us`）之前，可以用这个试跑页：

- 直接改两类任务的**到达时刻**和**所需 CPU 毫秒**，给每个预览填**截止时刻**；
- 用**同一批任务**同时试跑**两组「每周期额度 / 周期」**（页面上即方案 A / B）；
- 两类任务**共享每周期额度**，用满就停跑等下一周期，**已算进度跨周期保留**；
- 预览到截止时刻还没完成就**在该时刻终止**，**已用掉的额度照扣**；
- 缩图任务的 CPU 毫秒不必手填：试跑页内置**缩图 CPU 用时校准**，选定张数后用
  内置样图逐张实测缩放阶段的**进程 CPU 用时**，合计可一键回填到指定缩图任务；
- 策略可切换：**给预览留额度**（EDF 优先 + 每周期硬预留 R）或**让批任务先用**（缩图 FIFO 严格优先）；
- 逐项显示每个任务的**完成 / 超时时刻**，甘特图与时间带上**标出额度耗尽后停跑的时段**、周期边界与预览截止线，并给出两组对比和相对“无限额度基线”的缩图变慢百分比。

## 快速开始（Docker Compose，推荐）

```bash
# 在本目录（含 docker-compose.yml 的目录）执行
docker compose up --build
# 看到 gunicorn listening on 0.0.0.0:8000 后，浏览器打开
open http://localhost:8000        # Linux: xdg-open http://localhost:8000
```

- 服务：`preview-cpu-trial`，宿主机端口 **8000** → 容器 8000；
- 镜像基于 `python:3.11-slim`，启动命令为
  `gunicorn -w 1 -b 0.0.0.0:8000 app.web:app`（仿真为请求内无状态计算，单 worker 足够）；
- 带健康检查 `/api/health`；停止：`docker compose down`。

> 本仓库的开发/核对环境没有 Docker 守护进程，因此 Compose 未能在该沙箱内实跑；
> 同一 gunicorn 入口与全部路由已在本机用同版本依赖验证，详见
> [`docs/VERIFICATION.md`](docs/VERIFICATION.md)。

## 本地直接运行（不用 Docker）

需要 Python 3.11+：

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 方式一：gunicorn（与容器一致）
gunicorn -w 1 -b 127.0.0.1:8000 app.web:app

# 方式二：Flask 自带服务器（开发）
python -m app.web            # 或 flask --app app.web run --debug
```

打开 http://127.0.0.1:8000 。页面加载后会自动用内置示例批次试跑一次。

## 页面怎么用

1. **第 1 步 · 同一批任务**：表格每行一个任务，可选类型「预览 / 缩图」，
   编辑名称、到达时刻 ms、所需 CPU ms；预览行还要填截止 ms。
   可增删行、「恢复示例」。
2. **第 2 步 · 两组限额与周期**：每张方案卡填 `周期 period_ms` 与
   `每周期额度 quota_ms`（卡上实时显示等效单核 CPU 上限百分比），
   选策略；「预览留额」策略下可填 `预览硬预留 reserve_ms`。
   单核容器要求 `quota ≤ period`（如 800/1000 = 80%），前端与 API 都会校验。
3. **点「开始试跑 A / B」**：下方出现
   - 顶部两张结论卡 + 12 行指标对比表（预览达标/超时、缩图 makespan、
     基线、变慢 ms 与 %、停跑总时长等）；
   - 每个方案一块：统一时间量程的甘特图（停跑斜纹带、截止虚线、执行段、
     ✓/◆ 标记）、逐任务结果表（状态、完成/超时时刻、已用 CPU、执行段数、
     跨周期标记、较基线额外耗时）、逐周期额度使用条与停跑时段清单。

改任意输入后再次点击即可重跑；两组始终使用当前表格里的同一批任务。

### 缩图 CPU 用时校准怎么用

任务表里缩图行的「所需 CPU ms」默认手填，页面第 1 步下方的**校准卡**可实测：

1. 选**校准样图张数**（1–8，内置 8 张不同尺寸的内存样图，无需上传文件）；
2. 点**开始校准**：后台对每张样图跑一遍纯标准库的面积平均缩放，用
   `time.process_time()` 量**缩放阶段的本进程 CPU 用时**（整数毫秒），逐张显示
   待测 / 测量中 / 有效 / 重叠重测；
3. **服务一次只校准一批**，批次进行中再次发起会被拒绝（HTTP 409）；
4. 校准时照常可以点「开始试跑」：仿真**不必等整批测完**，已受理的仿真会
   **排到尚未开始测的样图前面**（正在测的那张不打断）；某张样本的测量窗口一旦
   与仿真执行时段**重叠就自动作废重测**，仿真**报错也一样**触发重测，其余已测好的
   有效样本保留；
5. 凑齐所选张数的有效样本后，卡片给出**合计 CPU 毫秒**；在「回填到缩图任务」
   下拉选一个缩图行并点**回填**，该值写入它的「所需 CPU ms」，随后即可直接试跑；
6. 校准**失败会显示原因并保留上次成功值**（回填仍取上次成功批次）；也可随时
   **取消校准**。校准状态保存在服务进程内，重启后清空。

## 仿真模型口径

- 时间单位为**整数毫秒**；单核上 1 ms CPU 工作 = 1 ms 执行。
- 周期 `[p·P, (p+1)·P)` 内两类任务合计最多消耗 `Q` ms 额度
  （对应 CFS quota/period）。额度按执行毫秒扣减；用满后本周期剩余时间
  停跑，跳到下一周期边界发放新额度；任务剩余工作量与已完成段保留。
- 调度以 1 ms 切片为记账粒度、可抢占；引擎用分块事件推进，结果与
  `tests/test_simulator.py` 中的 1ms 逐拍参考实现经 60 个随机场景比对一致。
- 策略：
  - `preview_reserve`：预览按**最早截止优先（EDF）**调度；`R` 为硬预留，
    缩图每周期最多用 `Q−R`，预留部分只给预览，预览用不完也不借给缩图
    （保守口径，便于看预留代价）。
  - `batch_first`：缩图按到达 FIFO **严格优先**，无缩图可跑时预览才按 EDF 填空。
- 预览在 `deadline_ms` 时刻仍未完成即终止于该时刻（`status=timeout`），
  已执行 CPU 照常计入周期用量；恰好在截止时刻完成算按时。
- 每组方案附带一次**同任务、同策略顺序、无限额度**的基线仿真，
  缩图完成时刻之差即限额导致的额外耗时。
- 模型不含调度开销、IO/解码、内存与网络；用于限额档位的**相对比较**，
  不替代真实压测。

## HTTP API

### `GET /api/defaults`

返回内置示例批次与两组默认方案（即页面“恢复示例”的数据）。

### `POST /api/simulate`

请求体：

```json
{
  "tasks": [
    {"id": "pv-1", "type": "preview", "name": "首页预览",
     "arrive_ms": 0, "cpu_ms": 180, "deadline_ms": 400},
    {"id": "th-1", "type": "thumb", "name": "相册批次1",
     "arrive_ms": 0, "cpu_ms": 500}
  ],
  "profiles": [
    {"id": "A", "name": "60%+预览留额", "period_ms": 1000, "quota_ms": 600,
     "policy": "preview_reserve", "reserve_ms": 240},
    {"id": "B", "name": "90%+批优先", "period_ms": 1000, "quota_ms": 900,
     "policy": "batch_first", "reserve_ms": 0}
  ]
}
```

`policy` 取 `preview_reserve` 或 `batch_first`；API 支持 1–4 组方案，
页面固定两组。响应 `runs[]` 中每个方案含：

- `tasks[]`：`status`（`done`/`timeout`/`capped`）、`finish_ms`、
  `timeout_ms`、`executed_ms`、`remaining_ms`、`segments`（合并后的执行区间）、
  `baseline_finish_ms`；
- `throttle_intervals`：额度耗尽停跑区间 `[[start,end), ...]`；
- `periods[]`：逐周期 `used_ms / preview_used_ms / thumb_used_ms /
  throttle_ms / utilization_pct`；
- `summary`：预览/缩图达标与超时计数、缩图 makespan 与基线、变慢百分比、
  停跑总时长等；
- 顶层 `comparison` 为两组的扁平对比指标。

校验失败返回 `400 {"error": "中文原因"}`。示例：

```bash
curl -s http://localhost:8000/api/defaults | curl -s -X POST \
  http://localhost:8000/api/simulate -H 'Content-Type: application/json' \
  -d @- | python3 -m json.tool | less
```

### 缩图 CPU 用时校准 API

`/api/simulate` 已被校准管理器包裹：每个仿真（含返回 400/500 的失败仿真）都会
登记一个执行窗口，用于与校准样本做重叠判断并触发重测。校准接口：

| 方法 / 路径 | 作用 |
| --- | --- |
| `GET /api/calibration` | 当前批次与上次成功值的完整状态（前端轮询） |
| `GET /api/calibration/samples` | 内置样图清单（尺寸、目标尺寸、字节数） |
| `POST /api/calibration/start` |  body `{"sample_count": n}`（1–8），发起一批，`202`；张数越界 `400`、已有批次在跑 `409` |
| `POST /api/calibration/cancel` | 取消当前批次；无批次时 `409` |
| `POST /api/calibration/apply` | body `{"task_id": "th-1"}`，返回上次成功合计 `cpu_ms`；无成功值 `409` |

`GET /api/calibration` 的 `batch.samples[]` 中每个样本含
`state`（`pending/measuring/valid/invalidated/failed`）、`attempts`、
`cpu_ms`、`invalidated_by_simulation` 与 `last_error`；顶层 `last_success`
在失败/取消后仍保留上一次成功批次。示例：

```bash
curl -s -X POST http://localhost:8000/api/calibration/start \
  -H 'Content-Type: application/json' -d '{"sample_count": 4}'
# 轮询直到 batch.status == "done"
curl -s http://localhost:8000/api/calibration
curl -s -X POST http://localhost:8000/api/calibration/apply \
  -H 'Content-Type: application/json' -d '{"task_id": "th-1"}'
```

## 目录结构

```
.
├── Dockerfile              # python:3.11-slim + gunicorn，含健康检查
├── docker-compose.yml      # 一键启动，映射 8000
├── requirements.txt        # Flask 3.1.3 / gunicorn 27.0.1
├── app/
│   ├── __init__.py
│   ├── simulator.py        # 核心仿真引擎（校验 + 分块事件调度 + 基线 + 汇总）
│   ├── scenario.py         # 内置示例批次与默认 A/B 方案
│   ├── samples.py          # 内置样图生成 + 纯标准库面积平均缩放 + 进程 CPU 测量
│   ├── calibration.py      # 校准批次管理：后台逐张测量、仿真插队、重叠作废重测、上次成功值
│   ├── web.py              # Flask 路由：页面、/api/simulate（含插队登记）、/api/calibration/*
│   ├── templates/index.html
│   └── static/{app.js,style.css}
├── tests/test_simulator.py # 12 个用例：跨周期、超时、策略、预留、60 例随机等价、API
├── tests/test_calibration.py # 24 个用例：样图缩放、批次、插队、重叠重测、失败保留、HTTP
├── scripts/run_tests.sh
└── docs/VERIFICATION.md    # 实测结果与余项
```

## 测试

```bash
pip install -r requirements.txt
bash scripts/run_tests.sh
# 或：python3 -m unittest discover -s tests -v
```

实测 36 个用例全部通过；关键实测数字、jsdom 前端冒烟与对照实验见
[`docs/VERIFICATION.md`](docs/VERIFICATION.md)。

## 已知边界 / 余项

- 本仓库交付时所在沙箱无 Docker，Compose 未在该处实跑（入口已用同版本
  gunicorn 验证）；在有 Docker 的主机上 `docker compose up --build` 即可。
- 仿真为确定性毫秒模型，未建模真实调度/IO 开销；结论用于档位相对比较。
- 硬预留为“不借用”保守口径；如需“预留可被批任务借用、预览到达再抢占”
  等更细策略，可在引擎中扩展。
- 页面固定两组方案编辑卡（API 已支持最多 4 组），暂无结果导出/存档。
- 校准样图与缩放器为**纯标准库内存实现**（无 Pillow 等第三方依赖），量到的是
  该缩放算法在当前容器/机型上的**本进程 CPU 用时**，用于给缩图任务一个可复核的
  数量级估计；与生产环境真实图片解码/编码、IO 链路不同，不能替代线上压测。
- 校准状态（含上次成功值）保存在**进程内存**，依赖 gunicorn 单 worker；
  多 worker 或重启后不保留。若要跨进程/重启持久化，需外接存储。
- 单张样图最多重测 8 次（持续被仿真打断才会触及），超限判整批失败并保留上次成功值。
