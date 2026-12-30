# agy-plugin-pixelwright

Pixelwright 是为 Antigravity 设计的确定性像素美术、精灵、瓦片与位图 UI 生产插件：先规划完整原生像素色图与几何约束，再通过固定 Aseprite Lua 机械绘制，交由隔离上下文的独立子代理完成像素/几何/色占比预算校验与视觉审查，最终交付单一可编辑多图层 `.aseprite` 主文件与确定性图集。

## 目录结构

```text
.
├── plugin.json                         # Antigravity 原生插件清单
├── mcp_config.json                     # Antigravity 原生 MCP stdio 配置（lazy loading）
├── install-local.py                    # 本地仓库快速挂载/同步脚本（Python 3.11+）
├── pyproject.toml                      # Python 包元数据
├── requirements.txt                    # 固定运行依赖（mcp==2.3.0, Pillow==13.0.0）
├── README.md
├── LICENSE
├── assets/logo.svg                     # 128×128 像素风矢量图标
├── agents/                             # 原生独立子代理（干净隔离上下文）
│   ├── pixelwright-implementer.md      # 独立实施者：执行 render_layer / export_atlas
│   └── pixelwright-reviewer.md         # 独立校验与视觉审查者：verify + 多视角预览 + review
├── skills/pixelwright/
│   ├── SKILL.md                        # 按需加载主工作流（零无关会话开销）
│   └── references/
│       ├── spec.md                     # 原生契约与 11 个 MCP 工具规范（pixelwright://contract）
│       └── roles.md                    # 角色边界与子代理交接清单
├── lua/                                # 固定 Aseprite Lua 动作（严禁外部注入脚本）
│   ├── runtime.lua
│   ├── doctor.lua
│   ├── render.lua
│   ├── inspect.lua
│   └── atlas.lua
├── scripts/
│   ├── launch.py                       # 零依赖 stdlib MCP 启动代理 + ${PLUGIN_DATA}/venv 管理
│   ├── server.py                       # 官方 MCP SDK 入口
│   ├── build_catalog.py                # 从实时 SDK 同步生成 catalog.json
│   ├── catalog.json                    # 预导出 MCP 工具与资源目录
│   ├── plan_helper.py                  # 纯 stdlib 通用参数化像素画布（编译到严格 RLE）
│   └── example_plan.py                 # 4×4 通用先验规划样例
├── src/pixelwright/                    # 核心契约、存储、进程隔离、运行时、验证与状态机
└── tests/                              # 完整通用单测与真实 Aseprite 端到端测试套件
```

## 前置条件与安装

- **Python 3.11+**（含 `venv` 与 `ensurepip`），宿主基础 Python 无需预先安装第三方包。
- **用户自行安装的 Aseprite**（支持脚本批处理；可通过 `aseprite_path`、`ASEPRITE_BIN`、`PATH` 或自动探测常见/Steam 标准安装路径定位）。

### 通过 GitHub 链接安装（推荐，需要 `agy` CLI）

```bash
agy plugin install https://github.com/charlesbases/agy-plugin-pixelwright
```

### 从本地目录校验与安装

```bash
agy plugin validate --strict .
agy plugin install .
agy plugin list
```

### 本地仓库快速挂载（适用于未安装 `agy` CLI 的 Antigravity App / IDE）

在仓库根目录运行本地挂载脚本（Windows 下以目录联接方式挂载运行时目录并同步顶层文件，自动排除 `tests/` 与缓存目录，不修改 `~/.gemini/config/config.json`；发现后默认启用）：

```bash
python install-local.py
```

或手动克隆到全局 / 工作区插件目录：

- **全局生效**：`~/.gemini/config/plugins/pixelwright`
- **工作区生效**：`<workspace>/.agents/plugins/pixelwright`

```bash
git clone --depth 1 https://github.com/charlesbases/agy-plugin-pixelwright.git ~/.gemini/config/plugins/pixelwright
```

> 若希望提前预热独立运行时依赖，可执行：
> ```bash
> python -B scripts/launch.py --prepare-runtime --runtime-dir "<abs-runtime-venv-dir>"
> ```

## 核心设计与能力

### 1. 零无关会话开销 + 隔离插件运行时

- **无常驻规则与 Hook**：不包含 `rules/AGENTS.md` 和 `hooks.json`，MCP 工具默认采用 Antigravity lazy loading，非像素任务零上下文干扰。
- **独立 `${PLUGIN_DATA}/venv` 运行时**：首次发现由 `scripts/launch.py` 纯标准库秒级响应；首次工具调用时在 Antigravity 分配的 `${PLUGIN_DATA}/venv` 中加锁准备并离线复用固定依赖，**绝不污染目标项目仓库**，单连接可无缝跨多项目工作。
- **安全进程与配置隔离**：仅执行内置固定 Lua；每次 Aseprite 作业使用独立 `.work/<job>` 配置目录并在 Lua 内校验 `app.fs.userConfigPath`（保护个人 Aseprite 配置与崩溃库）；Windows 采用 `CREATE_SUSPENDED` + Job Object 先挂入再恢复主线程，POSIX 采用独立进程组，杜绝孤儿进程。

### 2. 11 个 MCP 工具与严格状态机

| 工具 | 职责 |
| --- | --- |
| `doctor` | 检查独立 Python 运行时与 Aseprite 路径/来源（不启动 Aseprite）；传入 `asset_path` 时执行隔离配置探针 |
| `create_asset` | 创建项目内归属目录，冻结画布、调色板、图层顺序、需求、导线与可选共享 `style_file` |
| `submit_plan` | 冻结下一必填图层的完整 RLE 计划（内联或 `plan_file`），或提交已接受图层的受限矩形 `revision` |
| `revise_palette` | 提议原地审计调色板修订（保持透明/不透明类别与冻结 RLE 不变），经重绘与合成复审后原子提交 |
| `render_layer` | 通过固定 `render.lua` 从空白图像绘制当前计划层，或按新调色板批量重绘所有已接受层 |
| `verify` | Python 独立解码 RLE 并重开实际 ASE，核对像素、图层属性、几何断言、色彩占比直方图与预算、矩形外保护及图集像素/留白 |
| `review` | 绑定当前指纹与全部适用需求，记录独立视觉审查结论；`composite` 通过原子提交主文件，`atlas` 通过原子发布 |
| `compose` | 要求当前层机械校验与视觉审查均通过，核对候选合成图并进入合成验收门禁 |
| `export_atlas` | 从全部已接受层按确定性整数货架排版导出原生图集与元数据（无旋转、无缩放） |
| `status` | 查询阶段、下一步动作、完整性/锁状态、风格快照、哈希摘要与恢复指引 |
| `preview` | 只读预览当前图层/合成/图集（`<= 500 KB`），支持局部裁剪、最近邻放大 `(0, 16]`、项目底图叠放（`backdrop_path`）与多图 1:1 并排对比（`compare_paths`） |

### 3. 跨资产一致性与规划提效

- **共享风格包（`style_file`）**：多资产可共享项目内只读 `style.json`（统一调色板、单色可见像素占比上下限 `palette_budget`、统一尺度标尺 `metrics`、参考图路径与负向约束），`verify` 自动输出 `palette_distribution` 并在超预算时归类为 `plan_style_failure`。
- **通用参数化画布（`scripts/plan_helper.py`）**：纯标准库 `PixelCanvas` 提供矩形、描边、立体斜角面板、整数 Bresenham 直线、抖动填充、外轮廓描边、镜像对称与字符网格贴图，直接编译为合法无损 RLE 与精确 `bounds` 检查，避免手算游程长度出错。
- **AGY 原生角色隔离（`agents/`）**：内置 `pixelwright-implementer` 与 `pixelwright-reviewer`，在干净独立上下文中完成机械绘制与客观+视觉双重审查。

---

## 插件验证流程

新建或修改清单、MCP 配置、代码、Lua 脚本、技能或子代理后，按以下全链路执行验证：

```text
确定变更范围与验收标准
  → 清单、mcp_config、Frontmatter、链接、通用性与格式检查
  → 隔离目录安装脚本组件测试（install-local.py）
  → 全套单测 + 真实 Aseprite 端到端集成回归（tests/）
  → 实时 SDK 目录一致性核对（build_catalog.py ↔ catalog.json）
  → 本地临时挂载 + 宿主实时发现核对（GetAllPlugins / agy plugin list）
  → 精确清理临时测试产物与临时挂载，核对个人 Aseprite 配置与基线恢复
```

详细测试准备与运行命令见 [tests/README.md](tests/README.md)。

### 参考规范

- [Antigravity Plugins Guide](https://antigravity.google/docs/plugins)
- [Antigravity Build Plugins & Manifest Schema](https://antigravity.google/docs/build-plugins)
- [Antigravity MCP Servers](https://antigravity.google/docs/mcp)
- [Antigravity Custom Subagents](https://antigravity.google/docs/subagents)
- [MCP Python SDK v2](https://py.sdk.modelcontextprotocol.io/v2/)
- [Aseprite CLI & Scripting API](https://aseprite.org/docs/cli/)
