# RTAB-Map 点云与定位库

日常编辑和合图优先按 [点云编辑工作台](workbench.md) 操作。下文补充在本地原生 RTAB-Map 环境中回读、导出和定位回放的方法。数据库修订的交付件是修好的原生 `.db`，同版 PLY 和规划图用于核对和部署。

## 找对版本和故障

| 现场症状 | 先看的证据 | 优先动作 |
| --- | --- | --- |
| 同一楼梯上下多次出现双墙 | 原始 RGB-D、经过帧、图约束、回环前后的轨迹 | 用真重叠修回环，劣质经过仅在明确冲突的局部降权或剔除 |
| 开机几秒地图出现斜片 | 最早位姿、重力收敛、深度帧 | 用有稳定观测的同区段替换有偏片段，输出范围须可复查 |
| 两层平面错开或走廊弯曲 | 分楼层俯视、独立门槛和墙线、上下层平面关系 | 以有支持的墙角、楼梯平台和间距约束姿态，按实际建筑关系校直 |
| 补录覆盖足够，整图里仍缺路 | 独立补录图、保留底图、补片范围与源帧索引 | 先单独验收补录，找出真实增量，再补缺口 |

**先看原生观测。** 固定已验收底图和起始坐标。对视觉回环，选同一楼层、同一个角点或墙面和相容视角的节点对。查里程计丢失、曝光、Z 漂移、重复纹理及内点分布。回环可从两幅 RGB-D 原始图中找跨图约束，再用深度几何检查。走廊单一平面可能约束不住沿轴平移，应补可辨识的门洞、转角和多高度锚点。工具报告的 SQLite link type 保留原始数字，版本语义查对应 RTAB-Map 源码。连接一个图分量只能说明记录上有边，优化质量另行检查。

**配准再补片。** 先裁去不相干楼层，以相隔较远的物理锚点拟合刚体变换。用留出锚点、两个方向的重叠残差、截面及原始帧共同核验。ICP 在已知重叠区内细化，检查初值附近重复解、墙法向和沿主走廊方向的偏移。补片写入只覆盖缺测区，交界处用可信的共同表面压住重影。近邻距离阈值以实际采样密度和误差为依据，独立核对错位墙和走道宽度。相距较远的点可能是漂移产生的另一堵墙，距离阈值本身无法判真。

**校直做局部、位姿保持可追溯。** 先量修复范围两端的墙法向、截距和地面高度。直角/同层先验有测量支持时，在邻近转角固定锚点，做小范围的刚体修复。纯 PLY 移动只适合视觉候选。涉及原生定位时按受影响帧及过渡区构建连续的位姿修订，保留图边和原始图像。在匹配版本的 RTAB-Map Database Viewer 内，从工作副本验证约束和优化结果，或用安装版本提供的原生图优化接口重建。另存原生候选并重新导出 PLY、楼层栅格和楼梯入口。原生编辑前检查应用的命令帮助和库版本，避免直接写入未校验的 SQLite 二进制列。

## 原生库快照、导出和回放

用与项目相同的 RTAB-Map 构建。定制图边需要匹配实际加载的核心库。Linux 上可用 `ldd` 检查 `rtabmap-export`、`rtabmap-reprocess` 或定位进程加载的 `librtabmap_core`，并将该文件的 SHA-256 记入回执。遇到读图时的未知约束或自环断言，先核对这个库对 Link 类型的定义。保留原生边及其证据，通过使用匹配构建恢复读取。优先对候选工作副本使用 Database Viewer 中的约束管理、重算和保存入口。先查看 `rtabmap-export --help`，确认当前版本中读取已保存优化位姿的选项。支持 `--opt 2` 的版本可按下例在输出目录导出点云和位姿。

```bash
python3 - /ABS/source.db /ABS/candidate.db <<'PYTHON'
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

source, output = map(Path, sys.argv[1:])
source = source.resolve(strict=True)
output.touch(exist_ok=False)
with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
    with closing(sqlite3.connect(output)) as candidate:
        original.backup(candidate)
PYTHON
rtabmap-databaseViewer /ABS/candidate.db
rtabmap-export --cloud --poses --opt 2 /ABS/candidate.db
```

GUI 中加入约束前，保存可复查的两帧、父位姿和配准方向。优化后重新打开候选库，再导出。若工具版本或构建选项不同，以实际 CLI 帮助和包内启动参数为准。同一个场景中比较前后两版时，固定下采样、深度范围、相机外参和输出坐标。

在 ROS 2 中优先重用项目原来的定位 launch，指向候选数据库并启用定位模式。核对 `Mem/IncrementalMemory=false`、相机 RGB 与深度、里程计、TF 与 `use_sim_time`。在独立 ROS 域，启动定位后用 `ros2 bag play /ABS/held-out-bag --clock` 回放。每段重启定位或清除状态，记录 map 到 odom 的更新、匹配状态、预计层高和失败区间。启动参数和匹配话题由本项目的 ROS launch / RTAB-Map 版本确定。

如果留出观测已是 RTAB-Map 数据库，可以在支持这些选项的版本中使用 `rtabmap-reprocess -loc_null -p --Mem/IncrementalMemory false --Mem/LocalizationReadOnly true "$BASE_DB;$HELDOUT_DB" "$REPLAY_DB"`。输入作为一个用分号连接的参数，回放输出使用新路径。用同一组片段分别测试基准和候选。日志与定位 G2O 的核对见 [连续定位回放的输入和读法](recovery.md#连续定位回放的输入和读法)。原生补录可从 `rtabmap-reprocess -a --Mem/IncrementalMemory true "$BASE_DB;$SUPPLEMENT_DB" "$CANDIDATE_DB"` 的工作流起步，再独立核验两图间约束、回环、楼层对齐及留出定位。执行前使用本版的 `--help` 核对选项。

## 交付证据

- 归档源库/录包版本、原始节点标识、底图和补片哈希、变换方向、受影响范围、输入参考帧、配准残差、导出配置。
- 保存修复前后的同视角图、重影截面或墙线误差和关键接缝。对确认的真实缺失单独标记，保持未观测区域。
- 若交付定位，从未参与本次修复的录包冷启动。按楼层、经过段和方向统计成功段、逐帧通过率、恢复时间、高度和 XY 误差。部分关键帧找回后仍可能中间丢失，保持逐帧记录。
- 视觉地图合格后，继续以目标规划器验收同坐标的导航派生物。源 DB、定位候选和导航候选的版本对应关系要能按哈希核对。

参见 [RTAB-Map 源码及 Database Viewer](https://github.com/introlab/rtabmap)。
