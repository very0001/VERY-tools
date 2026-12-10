# RTAB-Map Fix

`rtabmap-fix/` 提供可安装的本地 MCP 和一份 Agent Skill。使用 [点云编辑工作台](https://github.com/very0001/VERY-ROS2-Web) 审核回环、优化位姿、另存局部或整图原生库，再用 MCP 检查实际文件、几何和路线证据。每个分区终版与合并整图的主交付件均为修好的原生 RTAB-Map `.db`。点云与规划图作为同版配套产物。

[工作台实操](references/workbench.md) 覆盖参考库管理、整图与指定两段回环、优化前后数据库、局部原生库、双库联合和逐次补录。门洞、楼层、阈值、选段和定位规划环境根据每次任务的观测与现场确定。

## 安装与接入

需要 Python 3.10+。Ubuntu / Debian 如果缺少 `venv` 或 `ensurepip`，先安装与当前 Python 版本匹配的 `python3-venv` 软件包。建议把代码与数据工作区分开，工作区可使用任意已有目录。

```bash
cd rtabmap-fix
python3 -m venv .venv
.venv/bin/python -m pip install .
```

从已安装版本升级时，更新本目录后再次运行安装命令，并重启客户端里的 MCP 服务。启动后应能看到 `rtabmap_compare_databases`。

支持本地 stdio 的 MCP 客户端可使用下列配置。把命令与工作区换成你的绝对路径。相对文件名基于 `--root`，新文件的父目录需要先建好。终端可用同一命令启动 stdio 服务。

```json
{
  "mcpServers": {
    "rtabmap_fix": {
      "command": "/ABS/rtabmap-fix/.venv/bin/rtabmap-fix",
      "args": ["--root", "/ABS/map-workspace"]
    }
  }
}
```

将整个 `rtabmap-fix` 目录（可省略 `.venv` 和缓存）复制或链接到客户端的技能目录，例如 Codex 的 `~/.agents/skills/rtabmap-fix` 或 Claude Code 的 `~/.claude/skills/rtabmap-fix`。阅读 [SKILL.md](SKILL.md) 或直接把这个目录交给另一个智能体。MCP 可独立使用，Skill 也能配合现有地图工具执行。

## MCP 工具

| 工具 | 输入和产出 |
| --- | --- |
| `rtabmap_inspect_database` | 只读检查原生 RTAB-Map SQLite 会话、正节点连通、候选节点对、观测覆盖及优化位姿载荷指纹，可同时核对定位先验覆盖 |
| `rtabmap_compare_databases` | 用 `before` 和 `after` 对照两个原生库，报告数据库指纹、连通和观测计数差、优化位姿载荷是否变化 |
| `rtabmap_audit_constraints` | 读取指定数据库的优化位姿，按区域核查实测配准边、拟合残差、独立留出和缺失节点 |
| `rtabmap_audit_composition` | 读取合图和各原生输入，按节点映射核对 RGB-D、标定、相邻图边、指定过渡区间和跨库边 |
| `rtabmap_mask_visual_recording` | 在新诊断库中屏蔽指定原生会话的视觉观测和索引，核对原生图与优化位姿 |
| `rtabmap_audit_localization` | 把单次冷启动回放与实际交付的定位库绑定，核对逐帧位置、错层和无新视觉匹配时长 |
| `cloud_inspect` | PLY 点数、属性、边界、哈希 |
| `cloud_fit_landmarks` | 对应点拟合刚体变换，支持留出对照 |
| `cloud_supplement` | 在基准坐标系给定的缺失区内选择补片，保护指定区域，预览双向重叠残差及去重结果，或写新 PLY |
| `cloud_move_region` | 局部刚性移点和法向处理，保留区域外几何 |
| `cloud_remove_regions` | 预览或移除选区重影，支持保护区 |
| `octomap_inspect` | 二进制 `.bt` 状态查询和哈希 |
| `octomap_voxelize` | 从点云生成占据层，未观测空间保留未知 |
| `octomap_apply_patch` | 逐体素、带原图哈希和证据的三态编辑，回读核对完整差值。省略 `output` 时预览 |
| `navigation_audit` | 校对地图和参数哈希、起终点、按顺序经过的三维门区、禁区和步长 |

PLY 接受 vertex-only v1.0 ASCII 或二进制标量属性，支持 RGB 等逐点属性。两份 PLY 用同一属性结构。输出为二进制小端 PLY，编辑坐标需要浮点属性。OctoMap 工具支持 `OcTree` 和 `ColorOcTree` 二进制 `.bt` 的占据数据，使用米及有符号最细网格键。需要完整概率或颜色的 `.ot` 文件以及回环图优化使用相应原生工具。

### 对照优化前后的数据库

把工作台下载的两份已关闭的数据库放在 MCP 的 `--root` 内，保留下载时的配准记录及成果版本。归档目录若使用符号链接，请将实际数据库文件一并复制到工作区。调用 `rtabmap_compare_databases`，例如传 `{"before":"base.db","after":"final.db"}`。`same_database_bytes` 对照主库和可用的非空 WAL 指纹。`delta` 为后库减前库。`observations` 的计数以正节点为单位，报告 RGB、深度、标定、扫描和特征字段的覆盖，旧架构不支持的项目返回 `null`。`optimized_pose_payloads_changed` 对照序列化 ID 与位姿载荷。载荷指纹用于追踪版本，实际几何和相机观测要在 RTAB-Map 中回读。合图重映射节点时，用成果报告中的节点映射建立对应关系。独立定位、离线规划及现场通行各自保存验收结果。

### 查看每个补录区域的约束是否成立

把拟合用的 RGB-D 相对变换和独立留出的观测按实际接缝分组，用成果节点映射换算到候选数据库的节点号。调用 `rtabmap_audit_constraints`，传 `{"database":"candidate.db","review_json":"review.json"}`。评审格式、相对变换方向和现场回放见 [大漂移与多区补录复验](references/recovery.md)。

合并多个分区后，用 `rtabmap_audit_composition` 核对映射与原观测。参数示例为 `{"database":"candidate.db","composition_json":"composition.json"}`。输入格式、选窗和合图流程见 [工作台原生合图](references/workbench.md#4-把多个分区接成一张原生整图)。

### 核对交付数据库的连续定位

若固定定位库采用缓存位姿作为自环先验，先调用 `rtabmap_inspect_database`，传 `{"database":"localization.db","pose_prior_coverage":true}`。结果报告缓存节点、已覆盖节点、缺失和重复节点样本，并按原生浮点变换载荷核对先验是否与缓存一致。可编辑建图库按任务的优化和留出要求独立检查。

用目标 RTAB-Map 对待交付的固定定位库做独立进程回放，保留运行时身份 JSON、完整 reprocess 日志和定位轨迹 G2O。对照坐标按回放时间戳登记。通过 `rtabmap_audit_localization` 传入 `database`、`run_identity`、`transcript`、`trajectory`、`references` 和本次验收所用误差与采样间隔上限。报告包含文件指纹、首次经核对的匹配时间、定位传播和无参考帧。按每条路段解读，楼梯入口、过渡及出口须分别有证据。详见 [连续定位回放的输入和读法](references/recovery.md#连续定位回放的输入和读法)。

## 从空工作目录运行样例

```bash
.venv/bin/python -m examples.make_demo /ABS/map-workspace
```

从仓库里的 `rtabmap-fix/` 目录运行此命令。样例生成合成 PLY、OctoMap、逐格补丁、路线计划、规划参数和两份合成回包。用下面三次调用练习，文件名相对工作区。

1. `cloud_supplement` 传 `base.ply`、`extra.ply`，变换取 `cloud-input.json` 的 `source_to_base`。用文件其余参数预览，查看 `added_points` 后追加 `output` 写新图。
2. `octomap_apply_patch` 传 `flat.bt` 和 `edit.json`，省略输出预览，另存 `flat-candidate.bt` 后用 `octomap_inspect` 查补丁键。
3. `navigation_audit` 用 `flat.bt`、`jie_3d.yaml`、`routes.json`，分别读 `receipt-direct.json` 与 `receipt-detour.json`。前者通过，后者因绕过必经区失败。实际工程按 [OctoMap 与跨层验收](references/octomap.md) 将侧门、半层平台和楼梯分别设为必经区。

### 在脚本中直接调用

以下示例从仓库的 `rtabmap-fix/` 目录运行，且已生成上述工作区。它对真实数据和合成数据使用同一实现。

```bash
.venv/bin/python - /ABS/map-workspace <<'PYTHON'
from pathlib import Path
import sys
from rtabmap_fix.cloud import merge_cloud
from rtabmap_fix.common import json_read
from rtabmap_fix.octree import patch_bt
from rtabmap_fix.routes import audit_routes

work = Path(sys.argv[1])
c = json_read(work / "cloud-input.json")
print(merge_cloud(work / c["base"], work / c["patch"], work / "joined.ply",
                  c["source_to_base"], c["add_region_m"], c["min_distance_m"],
                  reference_bounds=c["overlap_region_m"]))
print(patch_bt(work / "flat.bt", work / "flat-candidate.bt",
               json_read(work / "edit.json")))
print(audit_routes(work / "flat.bt", work / "jie_3d.yaml",
                   json_read(work / "routes.json"), json_read(work / "receipt-direct.json")))
PYTHON
```

## 采集真实的离线规划结果

`jie3d_capture` 使用已经安装、支持 `require_matching_request_stamp` 的 Jie 3D ROS 2 节点。先加载目标机器的 ROS 2 和工作区环境，再在工具目录执行。使用已安装 NumPy 的 ROS Python，或用 `--system-site-packages` 虚拟环境并验证能够导入 ROS 消息。捕获器运行独立进程，绑定本机 ROS 域和随机话题，发布 OctoMap、手动起点和测试目标，记录匹配请求时间戳的 Path。

```bash
python3 -m rtabmap_fix.jie3d_capture \
  --planner /ABS/install/octo_planner/lib/octo_planner/jie_path_node \
  --map /ABS/map-workspace/flat.bt --config /ABS/map-workspace/jie_3d.yaml \
  --plan /ABS/map-workspace/routes.json --output /ABS/map-workspace/native-receipt.json \
  --domain 162
```

Jie 3D 安装可用 `ros2 pkg prefix octo_planner` 定位二进制。目标构建需要发布对应坐标系的可通行层 Marker、提供 `/jie_path_node/get_meta`，并用 Path 的 header 保留同一次 PointStamped 请求时间戳，相关话题须兼容 transient-local QoS。捕获器会以 `OcTree` ROS 消息发布两种 `.bt` 共有的占据数据，并将输入文件原始 SHA-256 记入回包。目标规划器的原始回包包含二进制摘要与每条请求状态，应随验收报告归档。

其他规划器可由自己的适配器提供相同回包结构。按实际运行的地图和参数计算 SHA-256，记录 `frame`、`planner`、`map_sha256`、`config_sha256` 与 `routes`。每个路线 ID 对应原始 XYZ 数组，失败用空列表或 null。审计检查导出的路线几何和输入一致性，碰撞与脚下支撑由目标规划器检查，冷启动定位与现场通行另留证。

## 验证

```bash
.venv/bin/python -m pip install '.[test]'
.venv/bin/python -m pytest -q
```

本目录包含合成验收数据生成器和试验代码，可在其他环境复跑。另见 [工作台操作和验收](references/workbench.md)、[点云与定位库](references/rtabmap.md) 和 [OctoMap 与跨层验收](references/octomap.md)。实现使用 [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) 和 [Agent Skills 文件规范](https://agentskills.io/specification)。
