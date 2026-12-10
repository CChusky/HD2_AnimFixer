# 绝地潜兵2 动画骨骼通用修复器 (HD2_AnimFixer)

[English](README.md) | 简体中文

面向《绝地潜兵2》(Helldivers 2) 的无损动画/状态机修复工具。用于解决官方更新在原版骨架中添加或重排骨骼后（例如玩家第三人称 `cha_avatar` 由 `90` 根扩充到 `91` 根、在索引 `22` 插入 `attach_utility_slot` 并引发大范围骨骼索引重排），旧版本武器换弹、动作、状态机 Mod 在游戏中动作错位的问题。

## 核心特性

- **无需安装 Blender / HD2SDK，纯 Python 二进制直读直写**：基于 `Python 3.10+` 与 `lz4` 直接读取当前游戏目录的 `bundles.nxa` / `bundle_database.data` 精简包以及 Mod 补丁 `*.patch_*` 与 `.gpu_resources`。
- **模型 `.unit` 旧版 55 骨架 (`cha_avatar`) 升级与原版原点对齐**：
  - 自动识别内嵌旧版 `cha_avatar`（`5556372446766824087` / `0x4d1c334d294dfa97`）骨骼树的护甲/素体 `.unit`，自动补入新版新增骨骼（如 `attach_utility_slot`）、同步变化节点变换与层级、重映射 `MeshInfo.TransformIndex` / `BoneInfo.RealIndices` / 灯光绑定索引并重算 `BoneInfo.Bones` 逆绑定矩阵。
  - 自动对比 Mod 中每个 `.unit` 与游戏原版对应 `.unit` 的网格原点位置；若不一致，将原点移回原版原点并同步修正 `.gpu_resources` 顶点坐标（纯平移时法线/UV/权重逐字节零损保留）及逆绑定矩阵，确保游戏内世界空间几何不变。
- **双向正向 / 反向转换模式（`90 骨 ↔ 91 骨`）**：
  - 默认执行 **正向修复（90 → 91）**，将旧 Mod 迁移至当前最新游戏骨架；
  - 内置 **反向降级模式（91 → 90，支持 GUI 单选切换与 CLI `-r` / `--reverse`）**：可将新版 `91` 骨动画、状态机（含 BlendMask / Ragdoll / HKIK）以及 `55` 模型 `.unit` 逆向转回旧版 `90` 骨结构，ZIP 压缩包默认另存 `*_reversed.zip`。
- **自动识别动画所属骨架**：遍历本机最新原版状态机与 Unit 引用（`.state_machine → .unit → .bones`），自动判断补丁中每个 `.animation` 对应的目标骨架并缓存索引。
- **无损迁移关键帧与关联状态机**：原样保留压缩（`type=1/2/3`）和未压缩（`subtype=4/5/6`）关键帧字节，仅更新骨骼数量并重排 `initial_bone_states` 与关键帧骨骼索引：
  - 完整保留音效触发事件（`type=0, subtype=2`），不破坏换弹音效；
  - 对新增骨骼自动填入新版原版 `.unit` `TransformInfo` 静息姿势（叠加动画自动填入零增量位姿）；
  - 同步重映射受影响 `.state_machine` 中的 `BlendMask` 权重数组与 `Ragdoll` 骨骼索引。
- **内置历史骨架快照 + 姿态自动推断双保障**：
  - 仓库自带 [bones_history.json](snapshots/bones_history.json)（已收录本次更新前 `cha_avatar` 90 骨骼列表及当前版本全套 706 个原版骨架）；
  - 当遇到未留存快照的老骨架时，自动通过匈牙利算法对比原版动画初始姿态进行兜底推断，也可通过 `--old-bones` 手动指定旧版 `.bones`。
- **防误改保护与自动备份**：检测到补丁自带修改版 `.bones` 时默认警告并跳过，避免破坏自定义素体骨架；覆盖文件前自动备份至 `backups/<时间戳>/`，`.zip` 默认生成 `*_fixed.zip`。
- **中英双语界面 + 双击/拖放操作**：支持命令行 `--lang zh|en` 与图形窗口右上角实时切换语言，支持在 Windows 下直接拖拽文件夹、`.zip`、`.patch_*` 到窗内或 `.bat` 图标上运行。

## 安装与运行

### 方式一：下载 Windows 独立可执行版（推荐普通玩家，免装 Python）
1. 前往仓库右侧 [**Releases**](../../releases) 下载最新的 `HD2_AnimFixer-v*-win64.zip`。
2. 解压出 `HD2_AnimFixer.exe`，直接双击打开（或把 Mod 文件夹 / `.zip` / `*.patch_*` 直接拖到 `.exe` 图标上启动）。
3. 运行缓存、覆盖备份与新增骨架快照会自动保存在 `%LOCALAPPDATA%\HD2_AnimFixer\`。

### 方式二：从源码运行（Python 环境）
1. 安装 **Python 3.10+**（Windows 安装时请确保包含 Tkinter，官方安装包默认附带）。
2. 安装唯一外部依赖 `lz4`：
   ```bash
   pip install -r requirements.txt
   ```

## 快速上手

### 图形界面（Windows）
- 直接**双击** `Launch_HD2_AnimFixer.bat` 打开窗口，或者把 Mod 文件夹 / `.zip` 压缩包 / `*.patch_*` **直接拖到 `.bat` 图标上或拖进打开的窗口中**。
- 可先点 **「🔍 仅检测状态」** 排查，再点 **「🔧 一键备份并修复」** 执行修复与备份。
- 每次游戏大版本更新前，建议点一次右上角 **「保存当前游戏骨架快照」**，提前存下当前版本的 `.bones` 顺序。

### 命令行用法
```bash
# 仅检测，不修改任何文件
python hd2_anim_fix.py --check "Mod文件夹或补丁路径"

# 修复文件夹、*.patch_* 单文件或 .zip 压缩包（默认生成 *_fixed.zip）
python hd2_anim_fix.py "Mod文件夹" "某个动作Mod.zip"

# 反向模式：将新版 91 骨资产逆向转为旧版 90 骨（默认生成 *_reversed.zip）
python hd2_anim_fix.py --reverse "新版Mod文件夹" "新版Mod.zip"

# 保存当前游戏全套原版骨架快照，防范后续大更
python hd2_anim_fix.py --snapshot

# 切换语言或手动指定游戏 data / 旧版 .bones
python hd2_anim_fix.py --lang zh --game-data "C:\Program Files (x86)\Steam\steamapps\common\Helldivers 2\data" --old-bones old.bones "mod.patch_0"
```

## 适用边界说明

- 若 Mod 不仅改了动画，自身还附带替换了旧骨骼数的人物模型 `.unit` 和 `.bones`（例如自定义骨架素体包），仅升级动画会与其自带 `.bones` 产生冲突；工具会给出警告并默认跳过，需在导出工具内合入新骨骼重导。
- 若 Mod 在状态机里新增了原版完全不存在的自定义动画 ID 且未同包附带状态机映射，无法自动反查目标骨架。

## 运行自动化测试

单元测试完全使用自构造的 Stingray 二进制夹具，无需依赖本地 Helldivers 2 游戏文件即可在 Windows / Linux 上独立运行：

```bash
python -m unittest discover -s tests -v
```

## 更新日志

### v1.3.3

- **修复：修复后动画一播放就崩溃（枪械 / TPV 模组）。** 引擎自产动画按「时间优先、同一时间按骨架下标升序」存放；第三方导出的动画是「按骨分组」的顺序。当动画骨数小于骨架骨数时引擎容忍这种顺序，一旦升级到与骨架同为 91 骨便按规范顺序解析，顺序不符即错位崩溃。现在 `remap_bones` 在重映射骨索引、为新增骨补齐每帧关键帧之后，会按 `(时间, 骨架下标)` 重排关键帧（`subtype=2` 音效条目保持原位），实测可逐字节复现验证通过的修复产物。
- 其余修复同 v1.3.2（护甲原点 LOD 回退匹配、静默跳过转显式告警、CLI/GUI 打印版本号）。

### v1.3.2

- **修复：带动画的枪械 / TPV 模组修复后闪退。** 部分模组会把每一帧的每根骨都写满关键帧（等量关键帧布局，例如 `entries = 骨骼数 × 每帧条数`）。旧版在 90 → 91 骨架升级时只改了骨骼索引、没给新增骨插入关键帧，导致头部声明的骨骼数与每帧实际条目数不再匹配，引擎按固定步长读取时错位并崩溃。现在会检测两种等量布局（每帧 1 条/骨、每帧 2 条/骨）并为新增骨在每一帧补齐条目。
- **修复：护甲网格原点漏修。** 原点对齐依赖「与原版网格配对」，原逻辑只按 `mesh_id` 与节点 hash 匹配，模组改过节点名（例如 Blender 重名生成的 `g_helmet.001`）时会静默跳过。现在增加回退：同一 LOD 上原版只有唯一渲染网格时直接采用它，不再漏修。
- **改进：把静默跳过变成显式告警。** 未能在原版中找到对应网格的渲染网格数量、被 `--no-units` 跳过的 Unit 数、游戏索引里找不到主骨架 `cha_avatar` 的情况都会明确提示，而不是报告「无需修复」。
- **改进：命令行与图形界面都会打印当前工具版本**，便于快速确认是否在用旧版。

## 版权与使用许可

**版权所有 — 仅限非商业使用，且必须署名**（详见 [LICENSE](LICENSE)）

- 版权所有 © 2026 **CCHusky** & **Aiser**（All Rights Reserved）。
- 允许个人玩家及 Mod 作者免费用于非商业用途（自用、教学或修复免费分享的 Mod），允许在保留全部版权文件的前提下免费转发未修改的官方原版。
- **必须署名**：引用、推荐、制作视频教程或原样转载时，必须清晰署名 **CCHusky 和 Aiser** 并附带原仓库链接。
- **未经书面授权禁止商用与禁止公开发布二改/衍生版本**（不得打包进付费整合包、收费代修服务或擅自修改重分发）。
