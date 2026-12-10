# Helldivers 2 Animation & Skeleton Fixer (HD2_AnimFixer)

English | [简体中文](README.zh-CN.md)

A lossless, Blender-free binary fixer for **Helldivers 2** mods whose animations break after official game updates add or reorder bones in vanilla skeletons (for example, the update expanding third-person `cha_avatar` from `90` to `91` bones by inserting `attach_utility_slot` at index `22` and re-indexing the hierarchy).

## Features

- **Zero-dependency Stingray binary pipeline**: Directly reads Helldivers 2 `.nxa` slim archives (`bundles.nxa`, `bundle_database.data`, and loose bundles) plus mod `.patch_*` + `.gpu_resources` bundles in pure Python + `lz4` — no Blender or HD2SDK installation needed.
- **Model `.unit` `cha_avatar` ("55 skeleton") migration & origin reconfirmation**:
  - Automatically detects armor/model `.unit` files embedding an outdated `cha_avatar` (`5556372446766824087` / `0x4d1c334d294dfa97`) hierarchy, inserts newly added vanilla bones (such as `attach_utility_slot`), updates changed transforms/matrices/parents, remaps `MeshInfo.TransformIndex` / `BoneInfo.RealIndices` / `LightList`, and recomputes `BoneInfo.Bones` inverse bind pose matrices.
  - Compares each `.unit`'s mesh origins against its corresponding vanilla `.unit` in game data; whenever an origin disagrees with vanilla, moves the origin back to vanilla while preserving world-space geometry in `.gpu_resources` (leaving normals/UVs/weights bit-for-bit intact on pure translations) and keeping inverse bind matrices consistent.
- **Bidirectional Forward & Reverse Conversion (`90 <-> 91`)**:
  - Supports **Forward Fix (`90 -> 91`)** for updating legacy mods to current vanilla skeletons, AND **Reverse Mode (`91 -> 90` via `-r` / `--reverse` or the GUI Mode Selector)** to downgrade current animations, state machines (BlendMasks, Ragdolls, HKIK chains), and embedded `cha_avatar` 55 skeletons back to legacy layout (outputs `*_reversed.zip` for ZIPs).
- **Automatic skeleton resolution**: Maps every `.animation` and `.state_machine` asset in a mod back to its target vanilla `.bones` via `state_machine -> unit -> bones` links in the installed game files, and caches the game index per build.
- **Lossless remapping**: Preserves compressed (`type=1/2/3`) and uncompressed (`subtype=4/5/6`) keyframe payloads verbatim while updating bone counts and remapping `initial_bone_states` + keyframe bone indices:
  - Preserves sound trigger events (`type=0, subtype=2`) untouched.
  - Inserts vanilla `.unit` `TransformInfo` rest poses for newly added bones (or zero delta poses for additive animations).
  - Remaps matching `.state_machine` `BlendMask` weight arrays and `Ragdoll` bone indices when a mod edits a skeleton's state machine.
- **Built-in historical skeleton snapshots + fallback pose alignment**:
  - Ships `snapshots/bones_history.json` containing the verified pre-update `cha_avatar` (`90` bones) layout and current (`706` vanilla skeletons, including `cha_avatar` `91` bones and `fp_cha_avatar` `47` bones) so future updates can remap automatically.
  - Falls back to Hungarian minimum-cost pose alignment against vanilla animations when no historical `.bones` snapshot exists, or accepts `--old-bones`.
- **Safe custom-rig guard & backups**: Detects if a patch also overrides the target `.bones` itself and warns/skips by default to avoid breaking custom-rigged meshes. Backs up overwritten `.patch_*` files to `backups/<timestamp>/` (or emits `*_fixed.zip` for ZIP inputs).
- **Bilingual CLI & Drag-and-Drop Windows GUI**: Automatically detects Chinese or English locale, with a live `中文 / English` toggle in the GUI and `--lang zh|en` in the CLI.

## Installation

### Option 1: Standalone Windows EXE (No Python Required)
1. Download `HD2_AnimFixer-v*-win64.zip` from [**Releases**](../../releases).
2. Extract `HD2_AnimFixer.exe` and double-click it (or drag and drop a mod folder / `.zip` / `*.patch_*` directly onto `HD2_AnimFixer.exe`).
3. Runtime caches, backups, and updated skeleton snapshots are stored automatically in `%LOCALAPPDATA%\HD2_AnimFixer\`.

### Option 2: Run from Python Source
1. Install **Python 3.10+** (standard installer with Tkinter enabled on Windows).
2. Install the single runtime dependency:
   ```bash
   pip install -r requirements.txt
   ```

## Quick Start

### Graphical Interface (Windows)
- Double-click `Launch_HD2_AnimFixer.bat`, or drag and drop mod folders / `.zip` archives / `*.patch_*` files directly onto `Launch_HD2_AnimFixer.bat` or into the open window.
- Click **Check Only** (`仅检测状态`) to inspect without touching files, or **Backup & Fix** (`一键备份并修复`) to repair.
- Before future major game updates, click **Snapshot Current Skeletons** (`保存当前游戏骨架快照`) once to archive the current vanilla bone layouts.

### Command Line
```bash
# Scan only (no files modified)
python hd2_anim_fix.py --check "path/to/mod_folder"

# Fix folders, individual *.patch_* files, or .zip archives (creates *_fixed.zip by default)
python hd2_anim_fix.py "path/to/mod_folder" "path/to/mod_archive.zip"

# Reverse mode: convert current 91-bone assets back to legacy 90-bone layout (creates *_reversed.zip)
python hd2_anim_fix.py --reverse "path/to/new_mod_folder" "path/to/new_mod.zip"

# Snapshot current vanilla skeletons for future game updates
python hd2_anim_fix.py --snapshot

# Force English or Chinese output, or override game data / old .bones paths
python hd2_anim_fix.py --lang en --game-data "C:\Program Files (x86)\Steam\steamapps\common\Helldivers 2\data" --old-bones old.bones "mod.patch_0"
```

## Limitations

- **Modded `.unit` / `.bones` skinning**: If a mod replaces a character mesh and its own `.bones` file with an older skeleton (rather than only replacing weapon/reload `.animation` files), remapping animations alone will mismatch the mod's own `.bones`; those cases are flagged with a warning and skipped unless `--force-custom-bones` is passed.
- **Unindexed custom animation IDs**: Animations introduced purely under brand-new IDs not referenced by any vanilla or patch-local `.state_machine` cannot have their skeleton inferred automatically.

## Running Tests

The unit test suite is completely self-contained using synthetic Stingray binaries and requires no local Helldivers 2 installation:

```bash
python -m unittest discover -s tests -v
```

## Changelog

### v1.3.3

- **Fix: animation crash on playback after fixing (weapon / TPV packs).** Engine-authored animations store keyframes time-major with ascending bone index per timestamp, while third-party exporters write them bone-major. The engine tolerates that while the animation bone count differs from the skeleton, but once the clip is upgraded to 91 bones it parses the stream in canonical order, so the mismatched order desynchronises and crashes. `remap_bones` now sorts keyframes by `(time, bone index)` after remapping bone indices and completing the per-frame keyframes for inserted bones (sound-event entries keep their positions).
- Other fixes as in v1.3.2 (LOD fallback for renamed mesh nodes, explicit warnings instead of silent skips, version banner).

### v1.3.2

- **Fix: crash after fixing weapon / TPV animation packs.** Some mods key every bone on every frame (uniform keyframe layout, `entries = bone_count × keys_per_frame`). The 90 → 91 skeleton upgrade only remapped bone indices and never inserted keyframes for the added bone, so the header claimed one more bone than each frame actually contained; the engine then mis-walked the frame stream and crashed. Both uniform layouts (1 key per bone per frame, 2 keys per bone per frame) are now detected and completed for every added bone.
- **Fix: armour mesh origins could be skipped.** Origin alignment pairs each mesh with its vanilla counterpart; the old matcher only used `mesh_id` and node hashes, so mods that renamed their mesh nodes (for example Blender's `g_helmet.001`) were silently skipped. A fallback now uses the single vanilla render mesh on the same LOD when that LOD is unambiguous.
- **Improved diagnostics.** Unmatched render meshes, units skipped via `--no-units`, and a missing master skeleton (`cha_avatar`) in the game index are now reported explicitly instead of producing a clean "nothing to fix".
- **CLI and GUI now print the tool version**, making it obvious whether an outdated build is in use.

## License

**All Rights Reserved — Non-Commercial Use Only with Attribution** ([LICENSE](LICENSE))

- Copyright © 2026 **CCHusky** and **Aiser**.
- Free for personal, educational, and non-commercial mod fixing; unmodified copies may be shared free of charge with full copyright notice intact.
- **Attribution required**: Credit **CCHusky and Aiser** and link to this repository when referencing or redistributing unmodified copies.
- **No commercial use & no public derivative redistribution** without prior written permission.
