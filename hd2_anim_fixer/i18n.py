"""Bilingual (Simplified Chinese / English) localization catalog and OS locale detection."""

from __future__ import annotations

import locale
import os
from typing import Dict

SUPPORTED_LANGS = ("zh", "en")

_DEFAULT_LANG = "en"


def detect_system_lang() -> str:
    """Detect user's preferred language from env or Windows UI language."""
    for var in ("HD2_ANIMFIXER_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        val = os.environ.get(var, "").lower()
        if val.startswith("zh"):
            return "zh"
        if val.startswith(("en", "c.")):
            return "en"
    if os.name == "nt":
        try:
            import ctypes

            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            # Primary language ID 0x04 == Chinese
            if (lang_id & 0x3FF) == 0x04:
                return "zh"
            return "en"
        except Exception:
            pass
    try:
        loc = locale.getlocale()[0] or ""
        if loc.lower().startswith(("zh", "chinese")):
            return "zh"
    except Exception:
        pass
    return "en"


def set_default_lang(lang: str) -> str:
    global _DEFAULT_LANG
    norm = "zh" if lang.lower().startswith("zh") else "en"
    _DEFAULT_LANG = norm
    return norm


def get_default_lang() -> str:
    return _DEFAULT_LANG


STRINGS: Dict[str, Dict[str, str]] = {
    # Status tags
    "status.FIXED": {"zh": "[已修复]", "en": "[FIXED]"},
    "status.NEEDS_FIX": {"zh": "[需修复]", "en": "[NEEDS FIX]"},
    "status.OK": {"zh": "[无需修复]", "en": "[OK]"},
    "status.WARNING": {"zh": "[注意]", "en": "[WARNING]"},
    "status.ERROR": {"zh": "[失败]", "en": "[ERROR]"},

    # Index & dependency messages
    "err.no_lz4": {
        "zh": "未找到 lz4 解压模块。请执行 `pip install lz4` 或 `pip install -r requirements.txt`。",
        "en": "lz4 decompression module not found. Please run `pip install lz4` or `pip install -r requirements.txt`.",
    },
    "err.no_game_data": {
        "zh": "未找到 Helldivers 2 的 data 目录，请用 --game-data 指定路径。",
        "en": "Could not locate the Helldivers 2 `data` folder. Specify it via --game-data.",
    },
    "idx.scanning": {
        "zh": "正在扫描当前游戏资产索引（首次或游戏更新后执行一次，之后秒开）...",
        "en": "Indexing current vanilla game assets (one-time per game build; cached afterward)...",
    },
    "idx.done": {
        "zh": "索引完成 ({dt:.2f}s)：骨骼 {bones} 套 / 状态机 {sms} / 动画映射 {anims} 条。",
        "en": "Indexed in {dt:.2f}s: {bones} skeletons / {sms} state machines / {anims} animations mapped.",
    },

    # Fixer messages
    "fix.no_targets": {
        "zh": "未找到任何 *.patch_* 文件或 .zip 压缩包。",
        "en": "No *.patch_* files or .zip archives found in the provided paths.",
    },
    "fix.analyzing_patch": {"zh": "正在分析: {path}", "en": "Analyzing: {path}"},
    "fix.analyzing_zip": {"zh": "正在分析压缩包: {path}", "en": "Analyzing ZIP archive: {path}"},
    "fix.bad_patch": {"zh": "无法解析补丁文件: {err}", "en": "Failed to parse patch file: {err}"},
    "fix.no_anim_or_sm": {
        "zh": "补丁中不包含动画、状态机或模型 (.unit) 资源。",
        "en": "Patch contains no animation, state_machine, or unit assets.",
    },
    "fix.bad_unit": {"zh": "模型 Unit {id} 解析失败: {err}", "en": "Failed to parse unit {id}: {err}"},
    "fix.unit_55_detail": {
        "zh": "Unit {uid}: 检测到旧版 55 骨架 (cha_avatar)，将升级为最新骨架 (+{added} 骨骼, 更新 {updated} 节点)",
        "en": "Unit {uid}: outdated 55 skeleton (cha_avatar) detected; migrating to current vanilla (+{added} bones, {updated} nodes updated)",
    },
    "fix.unit_55_rev_detail": {
        "zh": "Unit {uid}: 检测到新版 55 骨架 (cha_avatar)，将逆向回退为旧版骨架 (-{removed} 骨骼, 恢复 {restored} 节点)",
        "en": "Unit {uid}: current 55 skeleton (cha_avatar) detected; downgrading to legacy layout (-{removed} bones, {restored} nodes restored)",
    },
    "fix.unit_origin_detail": {
        "zh": "Unit {uid}: 检测到 {meshes} 处网格原点与原版不一致，将移动至原版原点 (平移/修正 {verts} 顶点并保真几何)",
        "en": "Unit {uid}: {meshes} mesh origin(s) differ from vanilla; aligning to vanilla origin ({verts} vertices transformed preserving geometry)",
    },
    "fix.unit_no_gpu": {
        "zh": "Unit {uid} 需要平移原点以对齐原版，但缺少可用的 .gpu_resources 缓冲 ({err})，已跳过原点修正。",
        "en": "Unit {uid} needs origin alignment to vanilla, but lacks a valid .gpu_resources buffer ({err}); skipped origin fix.",
    },
    "fix.anims_skipped_by_flag": {
        "zh": "已按参数跳过 {count} 个动画/状态机资产的重映射（--no-anims），这些资产保持原样未修改。",
        "en": "{count} animation/state-machine asset(s) were left untouched because --no-anims was given.",
    },
    "fix.origin_unmatched": {
        "zh": "Unit {uid}: 有 {count} 个渲染网格在原版 Unit 里找不到对应网格（mesh_id 与节点名都对不上），无法比较原点，已跳过这些网格；如该模组确实存在原点偏移，请把此提示一并报告。",
        "en": "Unit {uid}: {count} render mesh(es) have no vanilla counterpart (neither mesh id nor node name matched), so their origins could not be compared and were skipped; report this line together with the mod if an origin offset is suspected.",
    },
    "fix.all_matched_units": {
        "zh": "已检查 {anims} 个动画、{sms} 个状态机、{units} 个模型 Unit：全部骨架与原点均与当前游戏版本一致，无需修复。",
        "en": "Checked {anims} animation(s), {sms} state machine(s), and {units} unit(s): all skeletons and origins match current game data.",
    },
    "fix.units_skipped_by_flag": {
        "zh": "已按参数跳过 {count} 个模型 Unit 的 55 骨架检查/更新（--no-units，或 GUI 未勾选「更新旧版 55 骨架」），这些 Unit 未做任何修复。",
        "en": "{count} unit(s) skipped for 55-skeleton check/update because unit fixing is disabled (--no-units or the GUI option is off); those units were not repaired.",
    },
    "fix.cha_master_missing": {
        "zh": "游戏数据索引中找不到主骨架 cha_avatar ({cha})，无法判断 {count} 个内嵌完整骨架的模型 Unit 是否需要升级：请确认「游戏 data」目录指向最新版 Helldivers 2（或用 --game-data 指定），必要时删除工具 cache 目录后重建索引。",
        "en": "Master skeleton cha_avatar ({cha}) is missing from the game index, so {count} unit(s) with a full embedded skeleton could not be checked: make sure the game data folder points at the current Helldivers 2 build (or pass --game-data), and delete the tool cache dir to rebuild the index if needed.",
    },
    "fix.all_matched_units_rev": {
        "zh": "已检查 {anims} 个动画、{sms} 个状态机、{units} 个模型 Unit：无需执行反向降级（已为目标旧版骨架或无历史对照）。",
        "en": "Checked {anims} animation(s), {sms} state machine(s), and {units} unit(s): no reverse downgrade needed (already legacy or no historical target).",
    },
    "fix.bad_anim": {"zh": "动画 {id} 解析失败: {err}", "en": "Failed to parse animation {id}: {err}"},
    "fix.bad_sm": {"zh": "状态机 {id} 解析失败: {err}", "en": "Failed to parse state machine {id}: {err}"},
    "fix.unresolved_anims": {
        "zh": "有 {count} 个动画 ID 未在原版状态机中索引到（若为自定义新增动画 ID 无法自动识别骨架）: {sample}",
        "en": "{count} animation ID(s) not indexed in vanilla state machines (custom newly-added IDs cannot auto-resolve skeleton): {sample}",
    },
    "fix.all_matched": {
        "zh": "已检查 {anims} 个动画、{sms} 个状态机：骨骼数量与当前游戏版本全部一致，无需修复。",
        "en": "Checked {anims} animation(s) and {sms} state machine(s): all bone counts match current game data.",
    },
    "fix.all_matched_rev": {
        "zh": "已检查 {anims} 个动画、{sms} 个状态机：无需执行反向降级（已为目标旧版骨架或无历史对照）。",
        "en": "Checked {anims} animation(s) and {sms} state machine(s): no reverse downgrade needed (already legacy or no historical target).",
    },
    "fix.custom_bones_guard": {
        "zh": "骨架 {bhx} 在本补丁内自带修改版 .bones ({old_cnt} 骨骼)，与当前原版 ({new_cnt} 骨骼) 不同；直接改动画会与其自带 .bones 冲突，已跳过（如需强制重映射请启用强制选项）。",
        "en": "Skeleton {bhx} has a custom overridden .bones ({old_cnt} bones) inside this patch vs vanilla ({new_cnt} bones); skipped to avoid breaking custom rig (use force option to override).",
    },
    "fix.custom_bones_guard_rev": {
        "zh": "骨架 {bhx} 在本补丁内自带当前版本 .bones ({old_cnt} 骨骼)；直接反向降级动画会与其自带 .bones 冲突，已跳过（如需强制降级请启用强制选项）。",
        "en": "Skeleton {bhx} has its own {old_cnt}-bone .bones inside this patch; skipped reverse downgrade to avoid breaking custom rig (use force option to override).",
    },
    "fix.how.override": {
        "zh": "用户指定的旧 .bones 精确匹配 (命中 {matched}/{old_cnt}, 移除 {removed})",
        "en": "Exact match via user-supplied old .bones ({matched}/{old_cnt} matched, {removed} removed)",
    },
    "fix.how.rev_override": {
        "zh": "用户指定的目标旧 .bones 精确匹配 (命中 {matched}/{old_cnt}, 移除 {removed}, 恢复槽位 {added})",
        "en": "Exact match via user-supplied target .bones ({matched}/{old_cnt} matched, {removed} removed, {added} legacy slots)",
    },
    "fix.how.snapshot": {
        "zh": "历史骨架快照精确匹配 ({old_cnt} → {new_cnt} 骨骼, 命中 {matched}, 新增 {added}, 移除 {removed})",
        "en": "Exact match via historical snapshot ({old_cnt} -> {new_cnt} bones, {matched} matched, {added} added, {removed} removed)",
    },
    "fix.how.rev_snapshot": {
        "zh": "历史旧版快照逆向匹配 ({old_cnt} → {new_cnt} 骨骼, 命中 {matched}, 移除 {removed}, 恢复槽位 {added})",
        "en": "Reverse match via historical snapshot ({old_cnt} -> {new_cnt} bones, {matched} matched, {removed} removed, {added} legacy slots)",
    },
    "fix.how.inferred": {
        "zh": "原版动画初始姿态自动推断匹配 (精确匹配率 {pct:.1f}%, 中位误差 {err:.4f})",
        "en": "Inferred via vanilla initial pose alignment ({pct:.1f}% exact match, median err {err:.4f})",
    },
    "fix.low_conf": {
        "zh": "骨架 {bhx} ({old_cnt} → {new_cnt}) 缺少历史快照，且自动姿态推断置信度过低 ({pct:.1f}% < 70%)，已跳过，请提供旧版 .bones。",
        "en": "Skeleton {bhx} ({old_cnt} -> {new_cnt}) lacks historical snapshot and pose inference confidence is too low ({pct:.1f}% < 70%); skipped, please provide old .bones.",
    },
    "fix.no_mapping": {
        "zh": "骨架 {bhx} ({old_cnt} → {new_cnt}) 缺少历史快照且无原版同名动画可供对照，无法自动重映射。",
        "en": "Skeleton {bhx} ({old_cnt} -> {new_cnt}) lacks both snapshot and vanilla animation reference; cannot auto-remap.",
    },
    "fix.skeleton_detail": {
        "zh": "骨架 {bhx}: {old_cnt} → {new_cnt} 骨骼 [{how}]",
        "en": "Skeleton {bhx}: {old_cnt} -> {new_cnt} bones [{how}]",
    },
    "fix.sm_ik_detail": {
        "zh": "状态机 {sm_id}: 检测到未更新的 IK 骨骼链 (unk02 HKIK)，将按 {old_cnt} → {new_cnt} 快照修复",
        "en": "StateMachine {sm_id}: detected stale IK bone indices (unk02 HKIK); repairing via {old_cnt} -> {new_cnt} snapshot",
    },
    "fix.zip_empty": {
        "zh": "压缩包内不包含 *.patch_* 文件。",
        "en": "Archive contains no *.patch_* files.",
    },
    "fix.zip_err": {
        "zh": "读取或重打包 ZIP 失败: {err}",
        "en": "Failed to read or repack ZIP archive: {err}",
    },

    # CLI
    "cli.desc": {
        "zh": "Helldivers 2 骨骼更新通用动画/状态机修复器（支持文件夹、*.patch_*、.zip）",
        "en": "Universal Animation & StateMachine Fixer for Helldivers 2 skeleton updates (folders, *.patch_*, .zip)",
    },
    "cli.arg.targets": {
        "zh": "待检测/修复的 Mod 文件夹、*.patch_* 文件或 .zip 压缩包路径（不传参数时启动图形界面）",
        "en": "Mod folders, *.patch_* files, or .zip archives to check/fix (launches GUI if omitted)",
    },
    "cli.arg.gui": {"zh": "打开图形界面", "en": "Launch the graphical interface"},
    "cli.arg.check": {"zh": "仅检测不修改任何文件", "en": "Check only without modifying files"},
    "cli.arg.reverse": {"zh": "反向模式：将当前新版原版骨架/动画/状态机/55模型逆向回退到历史旧版（如 91 → 90）", "en": "Reverse mode: downgrade current-version assets back to historical skeleton (e.g. 91 -> 90)"},
    "cli.arg.game_data": {"zh": "手动指定 Helldivers 2 data 目录", "en": "Path to Helldivers 2 `data` folder"},
    "cli.arg.old_bones": {"zh": "可选：手动指定旧版 .bones 文件用于精确映射（正向或反向目标骨架）", "en": "Optional legacy .bones file for exact bone mapping (forward source or reverse target)"},
    "cli.arg.zip_inplace": {"zh": "直接覆盖原 .zip（备份原文件），默认另存 *_fixed.zip（反向模式为 *_reversed.zip）", "en": "Overwrite source .zip in place (with backup) instead of writing *_fixed.zip (*_reversed.zip in reverse mode)"},
    "cli.arg.force_custom": {"zh": "即使补丁自带修改版 .bones 也强制重映射动画", "en": "Force remap even if the patch overrides .bones itself"},
    "cli.arg.no_units": {"zh": "跳过模型 Unit 内嵌 55 骨架 (cha_avatar) 迁移", "en": "Skip migrating outdated 55 skeleton (cha_avatar) inside .unit files"},
    "cli.arg.no_origins": {"zh": "跳过模型 Unit 原版原点位置对齐修正", "en": "Skip reconfirming/aligning .unit mesh origins to vanilla"},
    "cli.arg.no_anims": {"zh": "跳过动画/状态机重映射（仅修 Unit 骨架与原点）", "en": "Skip animation/state-machine remapping (only fix unit skeletons and origins)"},
    "cli.arg.allow_low": {"zh": "允许较低置信度的初始姿态推断映射", "en": "Allow lower-confidence fallback pose inference"},
    "cli.arg.snapshot": {"zh": "保存当前游戏全套原版骨骼到历史快照库，供后续版本更新使用", "en": "Snapshot all current vanilla skeletons into history store for future game updates"},
    "cli.arg.rebuild": {"zh": "强制重建当前游戏资产缓存", "en": "Force rebuild of current game asset index cache"},
    "cli.arg.lang": {"zh": "界面语言 (auto/zh/en)", "en": "Interface language (auto/zh/en)"},
    "cli.game_dir": {"zh": "游戏目录: {path}", "en": "Game data dir: {path}"},
    "cli.snap_saved": {
        "zh": "已更新历史骨架快照: 新增 {added} 条（当前共覆盖 {total} 套原版骨骼）-> {path}",
        "en": "Snapshot updated: +{added} new entries ({total} total skeletons recorded) -> {path}",
    },
    "cli.summary_hdr": {"zh": "\n================ 处理结果汇总 ================", "en": "\n================ Summary ================"},
    "cli.version_banner": {
        "zh": "HD2_AnimFixer v{version}（注意：模型 Unit 的 55 骨架修复从 v1.2.0 起才支持，旧版会显示「补丁中不包含动画或状态机资源」并拒绝修复）",
        "en": "HD2_AnimFixer v{version} (note: unit 55-skeleton repair requires v1.2.0+; older builds report \"no animation or state machine assets\" and refuse to fix)",
    },
    "cli.report_line": {
        "zh": "{tag} {label} (动画={fixed}/{total}, 状态机={sms}, 模型Unit={units}, 原点={origins})",
        "en": "{tag} {label} (anims={fixed}/{total}, sms={sms}, units={units}, origins={origins})",
    },
    "cli.warn_prefix": {"zh": "  ! 警告: {w}", "en": "  ! Warning: {w}"},
    "cli.backup_line": {"zh": "  > 原文件备份: {p}", "en": "  > Backup saved: {p}"},
    "cli.output_line": {"zh": "  > 输出文件: {p}", "en": "  > Output written: {p}"},

    # GUI
    "gui.title": {"zh": "Helldivers 2 动画/模型骨骼通用修复器 v1.3.0", "en": "Helldivers 2 Animation & Unit Skeleton Fixer v1.3.0"},
    "gui.lang_btn": {"zh": "语言: 中文 (切换 English)", "en": "Language: English (Switch 中文)"},
    "gui.sec.mode": {"zh": "0. 转换模式", "en": "0. Conversion Mode"},
    "gui.mode_dir.forward": {
        "zh": "正向修复（旧版 90 骨 → 新版 91 骨：修复旧 Mod 以适配最新游戏）",
        "en": "Forward Fix (Legacy 90 -> Current 91: update old mods for current game)",
    },
    "gui.mode_dir.reverse": {
        "zh": "反向降级（新版 91 骨 → 旧版 90 骨：将新版资产转回旧版骨架）",
        "en": "Reverse Downgrade (Current 91 -> Legacy 90: convert current assets back to old rig)",
    },
    "gui.sec.game": {"zh": "1. 游戏本体 data 目录（自动读取最新原版骨骼）", "en": "1. Game `data` Folder (Auto-loads current vanilla skeletons)"},
    "gui.btn.browse": {"zh": "浏览...", "en": "Browse..."},
    "gui.btn.snapshot": {"zh": "保存当前游戏骨架快照", "en": "Snapshot Current Skeletons"},
    "gui.lbl.old_bones": {"zh": "可选旧版 .bones 覆盖:", "en": "Optional old .bones:"},
    "gui.lbl.old_bones_rev": {"zh": "可选目标旧 .bones 覆盖:", "en": "Optional target old .bones:"},
    "gui.btn.pick_file": {"zh": "选择文件", "en": "Select File"},
    "gui.btn.clear": {"zh": "清除", "en": "Clear"},
    "gui.sec.targets": {"zh": "2. 待检测/修复的 Mod（可直接把文件夹 / .zip / *.patch_0 拖进窗口）", "en": "2. Target Mods (Drag & drop folders / .zip / *.patch_0 here)"},
    "gui.drop_hint": {
        "zh": "⬇ 将 Mod 文件夹 / .zip 压缩包 / 9ba626afa44a3aa3.patch_* 直接拖放到窗口中 ⬇",
        "en": "⬇ Drag and drop Mod folders / .zip archives / *.patch_* files anywhere in this window ⬇",
    },
    "gui.btn.add_dir": {"zh": "+ 添加文件夹", "en": "+ Add Folder"},
    "gui.btn.add_files": {"zh": "+ 添加 .zip/.patch 文件", "en": "+ Add .zip/.patch Files"},
    "gui.btn.remove": {"zh": "移除选中", "en": "Remove Selected"},
    "gui.btn.clear_list": {"zh": "清空列表", "en": "Clear List"},
    "gui.btn.open_backups": {"zh": "打开备份目录", "en": "Open Backups"},
    "gui.chk.dry_run": {"zh": "仅检测（不修改任何文件）", "en": "Check only (dry run)"},
    "gui.chk.zip_inplace": {"zh": "压缩包就地覆盖（否则生成 *_fixed.zip）", "en": "Overwrite .zip in-place (otherwise creates *_fixed.zip)"},
    "gui.chk.zip_inplace_rev": {"zh": "压缩包就地覆盖（否则生成 *_reversed.zip）", "en": "Overwrite .zip in-place (otherwise creates *_reversed.zip)"},
    "gui.chk.force_custom": {"zh": "强制重映射自带 .bones 的补丁", "en": "Force remap patches with custom .bones"},
    "gui.chk.fix_units": {"zh": "更新旧版 55 骨架 (cha_avatar)", "en": "Update old 55 skeleton (cha_avatar)"},
    "gui.chk.fix_units_rev": {"zh": "回退新版 55 骨架 (cha_avatar 91 → 90)", "en": "Downgrade new 55 skeleton (cha_avatar 91 -> 90)"},
    "gui.chk.fix_origins": {"zh": "对齐原版 Unit 原点位置", "en": "Align unit origins to vanilla"},
    "gui.btn.check": {"zh": "🔍 仅检测状态", "en": "🔍 Check Only"},
    "gui.btn.fix": {"zh": "🔧 一键备份并修复", "en": "🔧 Backup & Fix"},
    "gui.btn.fix_rev": {"zh": "🔄 一键备份并反向转换", "en": "🔄 Backup & Reverse"},
    "gui.sec.log": {"zh": "3. 执行日志与修复结果", "en": "3. Execution Log & Results"},
    "gui.status.ready": {"zh": "就绪：请拖入 Mod 文件夹、.zip 压缩包或 *.patch_* 文件", "en": "Ready: Drop Mod folders, .zip archives, or *.patch_* files"},
    "gui.status.snap_busy": {"zh": "正在读取游戏数据并保存骨架快照...", "en": "Indexing game data and saving skeleton snapshot..."},
    "gui.status.snap_done": {"zh": "快照已保存", "en": "Snapshot saved"},
    "gui.status.work_busy": {"zh": "正在分析与处理中...", "en": "Analyzing and processing..."},
    "gui.status.check_done": {"zh": "检测完成", "en": "Check complete"},
    "gui.status.fix_done": {"zh": "修复完成", "en": "Repair complete"},
    "gui.status.err": {"zh": "执行出错", "en": "Failed"},
    "gui.log.added": {"zh": "已添加 {added} 个目标（当前共 {total} 个）。", "en": "Added {added} target(s) ({total} queued)."},
    "gui.log.snap_hdr": {"zh": "=== 保存当前游戏原版骨架快照 ===", "en": "=== Saving Current Vanilla Skeleton Snapshot ==="},
    "gui.log.summary_hdr": {"zh": "\n----- 处理汇总 -----", "en": "\n----- Summary -----"},
    "gui.mode.check": {"zh": "仅检测模式", "en": "Check Only"},
    "gui.mode.check_rev": {"zh": "仅检测（反向 91 → 90）", "en": "Check Only (Reverse 91 -> 90)"},
    "gui.mode.fix": {"zh": "备份并修复模式", "en": "Backup & Fix"},
    "gui.mode.fix_rev": {"zh": "备份并反向转换（91 → 90）", "en": "Backup & Reverse (91 -> 90)"},
    "gui.log.start": {"zh": "\n=== {mode} ({count} 个目标) ===", "en": "\n=== {mode} ({count} target(s)) ==="},
    "gui.dlg.no_game_title": {"zh": "缺少游戏目录", "en": "Missing Game Folder"},
    "gui.dlg.no_game_msg": {"zh": "请先选择有效的 Helldivers 2\\data 目录。", "en": "Please select a valid Helldivers 2 `data` folder first."},
    "gui.dlg.no_targets_title": {"zh": "未添加目标", "en": "No Targets"},
    "gui.dlg.no_targets_msg": {"zh": "请先将 Mod 文件夹、.zip 或 *.patch_* 拖入窗口（或点击上方添加按钮）。", "en": "Please drag and drop folders, .zip archives, or *.patch_* files (or use Add buttons)."},
    "gui.dlg.pick_mod_dir": {"zh": "选择包含补丁的 Mod 文件夹", "en": "Select Mod Folder"},
    "gui.dlg.pick_files": {"zh": "选择 Mod 压缩包或补丁文件", "en": "Select Mod Archive or Patch Files"},
    "gui.dlg.pick_game": {"zh": "选择 Helldivers 2\\data 目录", "en": "Select Helldivers 2 `data` Folder"},
    "gui.dlg.pick_bones": {"zh": "选择旧版 .bones 文件（一般留空自动从快照匹配）", "en": "Select Old .bones File (leave blank for snapshot auto-match)"},
    "gui.dlg.pick_bones_rev": {"zh": "选择目标旧版 .bones 文件（一般留空自动从快照匹配 90 骨）", "en": "Select Target Legacy .bones File (leave blank for snapshot 90-bone auto-match)"},
    "gui.dlg.err_bad_game": {"zh": "无效的游戏 data 目录: {p}", "en": "Invalid game data folder: {p}"},
}


_DEFAULT_LANG = detect_system_lang()


def tr(key: str, lang: str | None = None, **kwargs) -> str:
    chosen = (lang or _DEFAULT_LANG)
    if chosen not in SUPPORTED_LANGS:
        chosen = "en"
    entry = STRINGS.get(key)
    if not entry:
        return key
    tmpl = entry.get(chosen) or entry.get("en") or key
    return tmpl.format(**kwargs) if kwargs else tmpl
