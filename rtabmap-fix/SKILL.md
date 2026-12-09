---
name: rtabmap-fix
description: Use when repairing or merging RTAB-Map RGB-D sessions and PLY maps, investigating missed loop closures, cleaning ghost surfaces, correcting bent corridors, or restoring missing traversability at doors, landings and stairs in an OctoMap.
compatibility: Local files. Optional rtabmap_fix_mcp uses Python 3.10+. Native database edits require the matching RTAB-Map tools. Live offline capture requires a compatible Jie 3D ROS 2 installation.
---

# 修复 RTAB-Map 与 OctoMap

## 开始前

1. 确认交付目标是视觉点云、原生定位库、规划图，还是三者。收集现有底图、录包或源库、会话与楼层关系、相机标定和位姿、地图坐标系、实际入口与门状态、规划器及参数。对比最近一次验收的具体版本。
2. 保留原始文件和已经确认的几何。记录输入 SHA-256、坐标变换方向、单位及版本，生成独立候选。在实时建图库停止写入后取一致快照。源数据库包含 SQLite WAL 时，用 SQLite backup API 获取副本。
3. 把用户说的结构当作先验，与 RGB-D、位姿、楼层标高和真实门洞核对。先复现问题，比较小幅修改前后。把不足以判断的门洞、缺测和低纹理列入待复核。

## RTAB-Map 与彩色 PLY

- **回环或同地点重影**。用 `rtabmap_inspect_database` 查看会话、正节点连通和候选节点对，结合原帧识别楼层与方向。先确认门框、墙角等对应，然后检查估计变换、深度几何和优化残差。只有经过原生图优化、重新导出和回放定位，才能确认回环修复。相似楼层和平行长走廊容易产生假匹配。
- **有好底图，只补缺口**。先按楼层和连续观测裁出补片。用 `cloud_fit_landmarks` 建立补录到基准的变换。用保留对应点和 `cloud_supplement` 的双向重叠残差检查是否错层、错墙。重叠段用于配准，写入范围限制在缺失区，门框、扶手、原有墙面纳入保护区。保留近重复过滤后的候选和填补数量。
- **弯墙或错误起始几何**。以跨接缝的墙线、门框和现场直角校验。用 `cloud_move_region` 小范围刚性调位，复核连接处和墙距。对重影和悬浮点，可用 `cloud_remove_regions` 预览命中并保护相邻真实结构。涉及 RTAB 定位必须同步对应图节点的位姿、地面层和导航派生物，再重新回读验证。
- 需要 native 导入、回环和多会话定位时，按 [点云与定位库](references/rtabmap.md) 使用与原库相符的 RTAB-Map 工具。PLY 的拼接、拟合或清理只提供几何证据。

## OctoMap 与三维规划

1. 用 `octomap_inspect` 核对分辨率、原图哈希和体素状态。把失败分类为起终点吸附、门叶/低顶碰撞、踏面断档、平台错高、未知区域或代价策略。先固定同一地图比较参数，出路线后必须核对实际经过的楼梯。
2. 逐段测地面、门槛、踏步、平台和净空。开门状态须有观测依据，记录门可能关闭的运行条件。用 `octomap_apply_patch` 先预览，再写出独立版本。每个修改标明原状态、目标状态、证据。只有可见清空证据支持 `free` 时才标为已知空闲，误占且未观测的单元回到 `unknown`。保留门框、扶手、台阶边沿和真实障碍。对少量踏面插补记录两侧支撑与插补范围。
3. 对每座楼梯定义一楼走廊、实际下段/中间平台/上段门口、二楼走廊。上下行各测一次，门口短段单独测，另设同层和错层对照。验收用目标规划器的路径，记录地图、规划参数及执行环境。通过 `navigation_audit` 把每条路线与楼梯顺序门区、起终点误差和禁区匹配。附近起终点之间的远距离绕行属于指定楼梯失败。
4. 先用硬件或人员允许的宽高和台阶规格，随地图保存参数。较小宽度或有限支撑间隙配合数据缺口的敏感性试验，必须标记为候选条件。缩小改动后复跑整组路径。离线规划、RGB-D 冷启动定位和现场通行分别留证。

具体体素语义、实测路径采集和案例见 [OctoMap 与跨层验收](references/octomap.md)。MCP 未接入时，可按 [工具安装和输入样例](README.md) 在本机运行模块，或用等价工具执行并保存相同证据。
