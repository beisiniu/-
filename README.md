# 低空物流网络规划实验室

**Low-Altitude Logistics Network Planning Lab** · 基于荷兰代尔夫特（Delft）真实三维城市数据的社区无人机配送网络规划与仿真平台

> 课程第 9 题「城市低空物流配送起降点选址及飞行风险评估」的完整本地实现：由作者与 AI 助手按 `docs/规划规范/` 的 03/04 契约从零编写，未复用旧「光谷 V2/V3」代码。仓库只包含源码、测试与文档；**运行数据不随公开仓库分发**（见下文「数据准备」）。

---

## 一句话简介

在 Delft 真实的 3DBAG LoD2.2 三维建筑、CBS 100 m 人口格与 Open-Meteo 历史天气数据上，做「楼顶起降点选址 → 风险感知航线 → 一天配送调度仿真 → 决策反事实与压力测试」的本地规划仿真软件：建筑、人口、天气是真数据，配送订单是**明确标注的合成需求**；它不飞真机、不审批空域，界面常驻「仅模型内可行」。

## 功能特性

- **四工作台**（浅色专业规划工作台，后端同端口托管前端）：
  - **A 城市与数据**：案例选择（500 m / 1 km / 2 km）、真实三维模型、数据质量摘要、筛选漏斗与被拒原因、来源与许可。
  - **B 站点布局**：草稿参数 → 冻结场景与网络 → 同条件求解随机/贪心/MILP 三方案 → 增一站 / 强制所选点 / 停所选站等决策动作 → 未覆盖需求格按原因分组。
  - **C 航线与任务**：最短 vs 低暴露路径对照、高度剖面、任务集生成与离散事件仿真回放（播放/倍速/时间轴/任务筛选）。
  - **D 压力测试与成果**：13 类实验、服务达标建议、故障恢复、运行档案与导出、Amazon 独立验证入口。
- **真实 LoD2.2 三维城市**：来自 3DBAG 原始分页的屋面 / 墙面 / 地面真实语义面（默认 500 m 样区 812 栋、37 个瓦片、21874 个面），不补造窗户、道路、树木、停机坪。
- **筛选漏斗可解释**：3760 个语义屋面 → 206 几何合格 → 106 合格池 → 103 每楼唯一 → 60 个分层抽稀候选；需求格从同一合格池匹配 29 个接收屋顶；被拒的每个面都给出原因码（太陡、太小、太低、质量差等）。
- **两阶段 MILP 选址**：先最大化人口权重覆盖，再最小化加权平均规划交付时间；带**证明状态**（只有严格满足「字典序最优 + 两阶段 gap 0 + 约束复核通过 + 数值有限」才标 `proven_optimal`，启发式如实标「未证最优」）。
- **离散事件仿真**：站点调度、机队、排队、拒单、逾期、同屋面 `local` 地面交接；完成率、准时率、P90、峰值队列、`released / not_released` 口径完整。
- **13 类实验**：K 预算、算法对比、路径策略、停站、需求倍数、天气档位、物资假设、缺数据敏感性、高程档位、固定总机队、稳定入选频率、随机订单配对（10 seed）、服务达标建议；每行带 `evidence_kind` 与 `ok / infeasible / time_limited / failed` 状态。
- **服务达标建议**：枚举 (K, 总机队) 组合并给 Pareto 前沿，例如「3 个站只配 2 架机完成率 13.38%，2 站 4 架 88.73%，3 站 8 架 90.14%」。
- **可复算导出与离线复算**：导出包 v2 逐成员 SHA256，离线 `replay` 能重跑并逐项核对（默认案例 87 项检查全过），被篡改的导出包直接拒绝。
- **冻结与诚实系统**：场景/网络/方案/任务集落地即冻结输入指纹（`STALE_INPUT` 校验）；草稿与冻结结果隔离；历史恢复不依赖浏览器缓存；失败、取消、不可行都如实展示，不伪装成功。

## 快速开始（本地运行）

> 原开发与验收环境为 **Windows 11 + Python 3.14 + Chromium 浏览器**；后端为纯 Python，其他平台可参考同样步骤运行，`.cmd` 入口脚本仅限 Windows。

### 1. 后端环境

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    |  macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"        # 运行时依赖见 pyproject.toml；[dev] 追加 pytest / httpx
```

`pyproject.toml` 中 `requires-python = ">=3.14"`，运行时依赖：`numpy`、`scipy`（HiGHS MILP 求解）、`shapely`、`pyproj`、`fastapi`、`uvicorn`、`pydantic`、`simpy`。

### 2. 前端构建

```bash
cd frontend
cp .env.example .env          # Windows cmd: copy .env.example .env
npm install
npm run build                 # tsc --noEmit && vite build → frontend/dist
```

- 前端栈：React 19 + TypeScript + Vite + deck.gl 9 + ECharts 6，全部资源本地打包，无 CDN / 在线瓦片 / WebFont。
- `frontend/.env` 决定数据源：`VITE_USE_MOCK=false` 时调用真实本地后端 `/api/v1`（**推荐**，`.env.example` 即此配置）；不建 `.env` 时前端默认走 `src/mocks` 的内置示例数据（仅用于离线看界面）。
- `scripts/build-frontend.cmd` 是原开发环境的便携 Node 构建脚本，依赖未入库的 `.toolchain/`；新环境请直接用上面的 `npm run build`。

### 3. 数据准备（重要：数据不随仓库分发）

案例包、原始数据缓存、显示派生包与运行档案体积约 1.5 GB，且包含第三方原始数据（3DBAG 分页等），**均未纳入本仓库**（`.gitignore` 已忽略 `data/`）。三种获取方式任选其一：

1. **课程离线运行包**：把课程提交的 `data/` 目录（含 `case_bundles/`、`raw_cache/`、`display/` 等）放回仓库根目录 `data/` 即可直接启动。
2. **重新拉取公开源**（需联网；数据源：3DBAG CityJSON API、PDOK/CBS 100 m 人口格、Open-Meteo 历史天气 API）：
   ```bat
   scripts\准备数据.cmd --case delft_500m_v1 --refresh --proxy http://127.0.0.1:<端口>
   ```
   按当前实现，只有同时给出 `--refresh` 与显式代理时准备进程才联网（代理仅作用于本次请求，不读取、不修改系统代理）；不带 `--refresh` 的普通路径只读本地冻结包/缓存、不联网。源地址白名单与数据口径见 `docs/规划规范/02_数据来源实测与自动获取规范.md`。
3. **已有缓存时离线重建**：`scripts\准备数据.cmd`（不联网，只读已冻结案例包或本地原始缓存）。

拿到案例包后，可选重建真实 LoD2.2 显示包（不建时前端退回「简化挤出」并显示降级徽标）：

```bash
python scripts/build_display_assets.py --case delft_500m_v1     # 或 --all
```

### 4. 启动与停止

```bat
scripts\启动平台.cmd
```

浏览器打开 `http://127.0.0.1:8765/`（已在运行时不会重复启动）。停止用 `scripts\停止平台.cmd`（只结束本程序登记在 `data\runtime\*.json` 的进程）。等价 CLI：`python -m lowair.api.launcher {start,stop,prepare}`（`start --no-browser`、`--data-root <目录>` 可指定隔离数据根）。

**30 秒上手**：A 页点 `加载内置案例` → `进入站点布局` → B 页 `计算网络` → `同条件求解三方案` → C 页 `生成任务集并仿真` → `播放` → D 页 `运行实验矩阵` / `运行服务达标建议` / `运行档案 → 下载结果包`。完整 14 步黄金路径见 `docs/用户操作指南.md`。

## 真实演示数字摘要（500 m 默认样区，K=2，seed 0）

口径：2026-12-15 评审修复后终验，来源 `docs/评审修复/04_终验记录.md`、`07_扩大案例现状测量.md` 与 `docs/实施日志与交接.md`；换参数数字会变。

| 环节 | 结果 |
|---|---|
| 案例 | `delft_500m_v1`：500 m × 500 m（0.25 km²），812 栋建筑、3760 个屋面语义面、30 个需求格（1 个 unknown 权重 0，不进覆盖率分母） |
| 筛选漏斗 | 3760 → 206 几何合格 → 106 合格池 → 103 每楼唯一 → **60 个候选**；接收屋顶 **29 个**，无接收点需求格 0 |
| 网络 | **3440 条路线** / 1800 条服务边 / **1244 条可用边**（含 21 条同屋面 `local`、1223 条飞行边） |
| 三方案（同条件） | 随机 84.55% / 281.79 s（启发式）；贪心 88.29% / 271.13 s（启发式）；**MILP 88.29%（3072.5/3480）/ 259.48 s**，字典序最优、两阶段 gap 0、已证明 |
| 决策动作 | 增一站 88.29% → 90.01%；强制选点同覆盖、8 格受益 / 15 格受损；停所选站余站覆盖 84.55%、1 格不可恢复 |
| 任务仿真（MILP 方案） | **142 任务 → 126 送达**（17 local + 109 flight）/ 16 拒单 / 0 逾期，完成率 = 准时率 **88.73%**；平均 755.17 s、P90 1477.02 s；总机 4、峰值队列 6 |
| 停一站后同任务集 | 121 送达 / 21 拒单，完成率 85.21%；总机 4 → 2 |
| 服务达标建议 | 12 组合（K∈{1,2,3,5} × 机队∈{2,4,8}，目标 80%）：7 组达标、7 个 Pareto 前沿；K=3 仅 2 架 → 13.38%；K=2 + 4 架 → 88.73%；K=3 + 8 架 → 90.14% |
| 导出与离线复算 | 15 运行 / 160 条目 / 982 KB 的 v2 可复算包；离线复算 87 项检查全部通过 |
| Amazon 独立校验 | 13 条路线、3129 个包裹、2051 个停靠，全部通过（不进入城市地图） |
| 扩大案例（修复后重测） | **1 km**（`delft_1km_v1`，1 km²，3557 栋，110 需求格）：候选 60、接收屋顶 109、可用边 4731（含 32 local）、MILP K=2 覆盖 **78.43%**、默认 4 架机仿真完成率 **32.85%**；**2 km**（`delft_2km_v1`，4 km²，11382 栋，400 需求格）：可用边 9163（含 50 local）、覆盖 **75.05%**、完成率 **11.52%**（仅作扩大基准，未跑决策/实验） |
| 自动化测试 | **838 passed, 1 skipped**（跳过项为 Windows 无 symlink 权限用例；完整数据 + Windows 环境实测记录） |

**三条值得强调的结论**：① 静态覆盖 ≠ 服务能力（3 站 2 架仅 13.38%，2 站 4 架 88.73%）；② 1 km 案例中静态规划把 86 个飞行格全分给一个站、另一站 2 架机闲置，静态交付时间与动态服务能力背离；③ 证明状态分等级：启发式不冒充最优，MILP 只在给定候选集与两阶段目标内称「已证明」。

## 目录结构

| 路径 | 内容 |
|---|---|
| `src/lowair/` | 后端 Python 包（17 个子包）：`sources/` 公开数据源抓取（白名单、无登录/无 key）；`case_bundles/` 不可变案例包构建与校验；`normalize/` 建筑/人口/天气标准化；`roofs/` 屋面提取与资格筛选、分层候选；`receivers/` 接收屋顶匹配；`routing/` 5 m 栅格避障路径、最短/低暴露策略、服务边与路线、时间模型；`risk/` 人口暴露代理指标；`siting/` 两阶段 MILP / 随机 / 贪心与证明状态；`simulation/` 合成任务集与离散事件仿真；`decisions/` 增站/强制/停站/恢复反事实；`benchmark/` Amazon 独立结构校验；`display/` LoD2.2 显示瓦片派生；`exports/` 可复算导出 v2 与离线复算；`jobs/` 作业队列、worker 与 13 类实验处理器；`api/` FastAPI 应用与启动器；`storage/` SQLite 运行档案与数据路径；`schemas/` 契约模型 |
| `tests/` | 后端自动化测试（77 个 `test_*.py` 测试模块，目录：`api/ benchmark/ contract/ data/ display/ roofs/ routing/ simulation/ siting/`） |
| `frontend/` | 前端源码与配置：`src/`（`workbenches/` 四工作台、`components/` 地图与图表、`state/` 状态与回放、`api/` 后端客户端、`mocks/` 离线示例）、`scripts/`、`package.json`、`tsconfig.json`、`vite.config.ts`、`.env.example` |
| `scripts/` | 用户入口 `启动平台.cmd`、`停止平台.cmd`、`准备数据.cmd`；开发脚本 `golden_path.py`（黄金路径）、`build_display_assets.py`（显示包）、`verify_export_replay.py`（离线复算）、`build-frontend.cmd` |
| `docs/` | 教程、操作指南、项目介绍、实施日志、规划规范、评审修复记录与证据 JSON、论文写作方法备忘（见下节索引） |
| `pyproject.toml` | Python 包定义（`lowair`，依赖固定版本）、`[dev]` 测试依赖、pytest 配置 |

**不随仓库分发**（`.gitignore` 忽略）：`data/`（案例包、原始缓存、显示包、场景/运行档案、验收截图，约 1.5 GB）、`evidence/`（第三方原始 3DBAG 分页与探针材料）、`.venv/`、`.toolchain/`、`.tmp/`、`frontend/node_modules/`、`frontend/dist/`、`frontend/.env`、`__pycache__/`、`.pytest_cache/`、`*.log`。

## 数据来源与许可

| 数据 | 来源 | 许可 | 用法 |
|---|---|---|---|
| 建筑与屋顶（LoD2.2） | 3DBAG 2024，© 3DBAG by tudelft3d and 3DGI（https://docs.3dbag.nl/en/copyright/） | CC BY 4.0 | 真实三维几何、屋面与高程（NAP 基准） |
| 100 m 人口格 | CBS `vierkant100`（PDOK，https://api.pdok.nl/cbs/vierkantstatistieken100m/ogc/v1） | CC BY 4.0 | 需求权重与人口暴露 |
| 历史天气 | Open-Meteo Historical Weather API（https://open-meteo.com/） | CC BY 4.0 | Delft 坐标 2024-06 历史风速（默认 8.63 m/s，`observed`） |
| Amazon Last Mile | Amazon Last Mile Routing Research Challenge（https://registry.opendata.aws/amazon-last-mile-challenge-dataset/） | **CC BY-NC 4.0** | **仅独立结构校验**（13 条路线 / 3129 包裹），不是 Delft 订单、不进入城市地图；数据不随本仓库分发 |
| 配送订单与机型/机队/物资等参数 | 本项目合成/假设（界面标 `assumed`） | — | 按人口权重 × 强度参数（默认 4 单/百居民/日）生成，seed 0 → 142 单；不是真实订单 |

- 数据许可各自归属原数据方，**不得套用到代码上**；直接使用 3DBAG、CBS、Open-Meteo 数据时请保留署名与许可链接（界面右下角与导出包 `licenses/` 中均已保留）。
- Amazon 样本为 **CC BY-NC 4.0**，仅限非商业研究使用，不得改标为 MIT 或 CC BY；其数据仅存在于课程离线材料中，不在本仓库中。
- **代码许可**：本项目代码**未声明许可**（`pyproject.toml` 未声明，仓库不附开源许可证），属课程项目、作者保留权利；导出包中的 `licenses/CODE_LICENSE.txt` 口径一致——「本项目的代码许可未在 pyproject.toml 中声明；本导出包不主张任何代码许可」。如需引用或复用代码请联系作者。

## 边界声明（不能误读的四件事）

1. **仅模型内可行**：界面里所有「可行 / 最优 / 达标」只在这份建筑模型、候选集与假设参数内成立；不评估产权、许可、空域审批、屋顶承载力、树木电线、连续地形、微尺度风场，不宣称现实世界最优。
2. **几何候选 ≠ 获准起降点**：屋顶只按倾角、面积、净空、质量标记筛出，`permission_status` 恒为 `unknown`，不证明产权、消防、通行或运营许可。
3. **人口暴露是代理指标**：低暴露航线的代价是「人口密度加权的广义里程」，不是事故率或死亡率；走廊内无人口数据的部分如实披露 `unknown` 比例。
4. **订单是合成的**：配送需求按公开人口数据加权合成，用于规划仿真演示；没有成本来源，因此不做货币成本结论，也不宣称全局联合最优。

本工具是**规划仿真实验室**，不是飞控系统、不是真实飞行、不是空域审批或航行服务。

## 测试与复现命令

在仓库根、激活 `.venv` 后（完整数据在 `data/` 时数字如下；缺少真实案例包时依赖它的少量用例会自动跳过）：

```bash
# 后端自动化测试（记录值：838 passed, 1 skipped）
python -m pytest tests -q

# 黄金路径：按契约顺序把 500 m 主链真实算完并落盘 data/runs/golden_path/
python -X utf8 scripts/golden_path.py

# 重建真实 LoD2.2 显示包（输出 data/display/<case_id>/lod22-v1/）
python scripts/build_display_assets.py --case delft_500m_v1

# 离线复算：用导出包对照案例包重跑并逐项核对（退出码 0/1）
python -m lowair.exports.replay <export.zip> --case-bundle data/case_bundles/delft_500m_v1

# 前端类型检查 / 构建 / mock 自测
cd frontend && npm run typecheck && npm run build && npm run selftest
```

评审修复终验时的原始命令（Git Bash）：`PYTHONDONTWRITEBYTECODE=1 ./.venv/Scripts/python.exe -m pytest tests -p no:cacheprovider -o addopts="" -q`，结果 `838 passed, 1 skipped`。

> 注：该结果是完整开发目录（含 `evidence/` 原始样片缓存，未随本仓库发布）下的口径；克隆本仓库后运行同一命令，约 40 余条依赖 `evidence/` 样片的数据层/校验测试会因缺少样片报错，属预期，其余测试通过。

## 文档索引

| 文档 | 内容 |
|---|---|
| [`docs/项目介绍_给用户.md`](docs/项目介绍_给用户.md) | 30 秒 / 3 分钟介绍底稿、真数据 vs 合成假设、最新结果与三条结论、评审修复 R01–R07、诚实的未完成清单、术语小抄 |
| [`docs/用户操作指南.md`](docs/用户操作指南.md) | 启动/停止/准备数据、四工作台导览、14 步黄金路径、指标口径、常见问题、已知限制、术语表 |
| [`docs/实施日志与交接.md`](docs/实施日志与交接.md) | 当前状态、评审修复清单、模块与契约现状、环境与复跑命令、未完成与已知限制 |
| [`docs/低空物流网络规划实验室_上机操作教程.pdf`](docs/低空物流网络规划实验室_上机操作教程.pdf) | 24 页零基础图文教程：术语小抄、17 张实机截图、流程图、指标/证明口径表、数据层专章、FAQ |
| [`docs/论文写作_方法细节备忘.md`](docs/论文写作_方法细节备忘.md) | 写论文必须交代的方法细节：60 候选与分层规则、接收屋顶、路线/边计数、时间与风速、暴露口径、证明状态、数据分层 |
| [`docs/规划规范/`](docs/规划规范/) | 规划文档：`00_结论与下一位AI入口.txt`、`01_数据驱动项目总蓝图.md`、`02_数据来源实测与自动获取规范.md`、`03_架构算法与接口实施契约.md`（算法口径权威）、`04_AI分工任务与验收门槛.md` |
| [`docs/评审修复/`](docs/评审修复/) | 独立评审后的修复档案：`00_裁定与契约冻结.md`、`01_基线复现.md` + `01_基线反例复现.json`、`03_前端重构记录.md`、`04_终验记录.md`、`06_三维与体验打磨.md`、`07_扩大案例现状测量.md`，以及 `evidence/` 下真实 HTTP 全链、导出/复算、黄金路径与扩大案例结果 JSON |

## 实现范围与增量

- 本仓库是课程第 9 题「城市低空物流配送起降点选址及飞行风险评估」的**完整本地实现**：数据获取与标准化、屋面筛选与候选、接收屋顶匹配、避障路径与风险代理、两阶段选址、任务生成与事件仿真、决策反事实、13 类实验、服务达标建议、导出与离线复算、四工作台前端与真实三维显示。
- 由用户与 AI 助手按 `docs/规划规范/03_架构算法与接口实施契约.md`、`04_AI分工任务与验收门槛.md` 从零实现；**没有复用旧「光谷 V2/V3」代码或人工采集数据**。
- 初版经独立评审挑出 7 类反例（会穿楼、假最优、覆盖历史、导出不可复算、界面难用等），已逐项修复并配「旧代码会挂、新代码通过」的回归测试，测试数 697 → 838 passed；修复过程与证据完整保留在 `docs/评审修复/`。
- 主要第三方依赖：Python 侧 `numpy`、`scipy`、`shapely`、`pyproj`、`fastapi`、`uvicorn`、`pydantic`、`simpy`、`httpx`（测试）；前端 `React`、`deck.gl`、`ECharts`、`Vite`、`TypeScript`。
- 未做/未验证（诚实清单）：真实飞行安全与空域审批、成本与预算约束、时变风场、2 km 案例的决策/实验与前端验收、第二台电脑与真实断网冷启动、在线 `--refresh` 重抓的耗时与内存复测等——详见 `docs/实施日志与交接.md` 与 `docs/项目介绍_给用户.md` 第 8 节。

## 致谢与引用

- **3DBAG** — © 3DBAG by tudelft3d and 3DGI，CC BY 4.0，https://docs.3dbag.nl/en/copyright/
- **CBS / PDOK** — CBS vierkantstatistieken 100 m（`vierkant100`），CC BY 4.0，https://api.pdok.nl/cbs/vierkantstatistieken100m/ogc/v1
- **Open-Meteo** — Open-Meteo.com Historical Weather API，CC BY 4.0，https://open-meteo.com/
- **Amazon Last Mile Routing Research Challenge** — CC BY-NC 4.0，仅用于独立结构校验，https://registry.opendata.aws/amazon-last-mile-challenge-dataset/

> 本仓库文档中的本机绝对路径均已替换为 `<仓库根>`、`<用户名>` 等占位符；课程论文与答辩演示材料（Word/PDF/PPTX 等）不随本仓库发布，仅作为课程成果另行提交。
