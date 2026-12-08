"""Self-contained portable unit & integration tests for HD2_AnimFixer (no local game files required)."""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hd2_anim_fixer.cli import build_parser, format_report
from hd2_anim_fixer.fixer import fix_targets, process_patch_bytes
from hd2_anim_fixer.game_index import BoneSnapshotStore, GameIndex
from hd2_anim_fixer.i18n import tr
from hd2_anim_fixer.stingray import (
    ANIM_TYPE,
    BONES_TYPE,
    PATCH_MAGIC,
    SM_TYPE,
    UNIT_TYPE,
    AnimationAsset,
    BonesData,
    PatchArchive,
    PatchRecord,
    RawBoneInitialState,
    StateMachineAsset,
    murmur32_hash,
)

FAKE_UNIT_ID = 0x1111222233334444
FAKE_BONES_ID = 0x1111222233334444
FAKE_SM_ID = 0x1111222233334444
FAKE_ANIM_NORM_ID = 0xAAAABBBBCCCC0001
FAKE_ANIM_ADD_ID = 0xAAAABBBBCCCC0002

OLD_NAMES = ["root", "pelvis", "l_arm", "r_arm", "head"]
# Reordered + inserted "utility_slot" at index 2!
NEW_NAMES = ["root", "pelvis", "utility_slot", "r_arm", "l_arm", "head"]

OLD_POSES = {
    "root": ([0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 1.0], [1.0, 1.0, 1.0]),
    "pelvis": ([0.0, 0.9, 0.0], [0.0, 0.0, 0.0, 1.0], [1.0, 1.0, 1.0]),
    "l_arm": ([0.2, 1.4, 0.1], [0.0, 0.1, 0.0, 0.994987], [1.0, 1.0, 1.0]),
    "r_arm": ([-0.2, 1.4, 0.1], [0.0, -0.1, 0.0, 0.994987], [1.0, 1.0, 1.0]),
    "head": ([0.0, 1.7, 0.0], [0.0, 0.0, 0.0, 1.0], [1.0, 1.0, 1.0]),
}
NEW_EXTRA_POSE = ([0.15, 0.95, -0.05], [0.0, 0.0, 0.0, 1.0], [1.0, 1.0, 1.0])


def _build_bones_blob(names: List[str]) -> bytes:
    hashes = [murmur32_hash(n) for n in names]
    n = len(names)
    blob = bytearray(struct.pack(f"<II6f{n}I6I", n, 6, *([0.0] * 6), *hashes, *([n] * 6)))
    for name in names:
        blob.extend(name.encode("utf-8") + b"\x00")
    return bytes(blob)


def _build_unit_blob(bones_id: int, sm_id: int, names: List[str], poses: Dict[str, Tuple[List[float], List[float], List[float]]]) -> bytes:
    ntr = len(names)
    tr_off = 0x40
    # Layout matching UnitHeaderInfo: 0x08 bones_ref, 0x20 sm_ref, 0x34 tr_off
    tr_size = 16 + 132 * ntr + 4 * ntr
    buf = bytearray(tr_off + tr_size)
    struct.pack_into("<Q", buf, 0x08, bones_id)
    struct.pack_into("<Q", buf, 0x20, sm_id)
    struct.pack_into("<I", buf, 0x34, tr_off)
    struct.pack_into("<I", buf, tr_off, ntr)
    for i, name in enumerate(names):
        pos, _, scale = poses[name]
        # Identity 3x3 basis + translation + scale
        m16 = [
            1.0, 0.0, 0.0,
            0.0, 1.0, 0.0,
            0.0, 0.0, 1.0,
            pos[0], pos[1], pos[2],
            scale[0], scale[1], scale[2], 0.0,
        ]
        struct.pack_into("<16f", buf, tr_off + 16 + 64 * i, *m16)
        struct.pack_into("<I", buf, tr_off + 16 + 132 * ntr + 4 * i, murmur32_hash(name))
    return bytes(buf)


def _build_hkik_blob(type0_bones: Tuple[int, int, int, int], type1_bones: Tuple[int, int, int, int]) -> bytes:
    """Build realistic Stingray unk02 HKIK blob containing one type=0 (140B) and one type=1 (92B) entry."""
    c0 = bytearray(140)
    struct.pack_into("<4I", c0, 0, 0, 2, 0x60A87DCE, 5)
    struct.pack_into("<4h", c0, 0x10, *type0_bones)
    struct.pack_into("<I", c0, 136, 0x4B494B48)

    c1 = bytearray(92)
    struct.pack_into("<4I", c1, 0, 1, 2, 0x0C92A44D, 5)
    struct.pack_into("<6h", c1, 0x10, type1_bones[0], type1_bones[1], type1_bones[2], type1_bones[3], -1, 3)
    struct.pack_into("<I", c1, 88, 0x4B494B48)

    off0 = 12
    off1 = off0 + len(c0)
    return struct.pack("<3I", 2, off0, off1) + bytes(c0) + bytes(c1)


def _build_sm_blob(
    anim_ids: List[int],
    bone_weights: List[float],
    ragdoll_bones: List[int],
    unk02_blob: Optional[bytes] = None,
) -> bytes:
    # Minimal valid StateMachine blob matching StingrayStateMachine layout
    hdr = [0] * 20
    hdr[1] = 1  # layer_count
    hdr[2] = 0x50  # layer_data_offset
    buf = bytearray(0x50)
    # Layer table at 0x50: count=1, rel=8 -> Layer at 0x58
    layer_off = len(buf)
    buf.extend(struct.pack("<II", 1, 8))
    # Layer at 0x58: magic=0, default=0, num_states=1, state_rel=16 -> State at 0x68
    buf.extend(struct.pack("<IIII", 0, 0, 1, 16))
    # State: name(u64), type(u32), anim_count(u32), anim_rel(u32), 88 pad, blend_mask_idx(u32), then anim_ids
    state_hdr_size = 20 + 88 + 4
    buf.extend(struct.pack("<QIII", 0xDEADBEEF, 0, len(anim_ids), state_hdr_size))
    buf.extend(bytearray(88))
    buf.extend(struct.pack("<I", 0))  # blend_mask_index = 0
    for aid in anim_ids:
        buf.extend(struct.pack("<Q", aid))
    while len(buf) % 4 != 0:
        buf.append(0)

    # Blend masks
    hdr[7] = 1
    hdr[8] = len(buf)
    buf.extend(struct.pack("<II", 1, 8))
    buf.extend(struct.pack(f"<I{len(bone_weights)}f", len(bone_weights), *bone_weights))
    while len(buf) % 8 != 0:
        buf.append(0)

    if unk02_blob:
        hdr[13] = len(unk02_blob)
        hdr[14] = len(buf)
        buf.extend(unk02_blob)
        while len(buf) % 8 != 0:
            buf.append(0)

    # Ragdolls
    hdr[17] = len(ragdoll_bones)
    hdr[18] = len(buf) if ragdoll_bones else 0
    for rb in ragdoll_bones:
        buf.extend(struct.pack("<I", rb) + bytearray(52))

    struct.pack_into("<20I", buf, 0, *hdr)
    return bytes(buf)


def _build_anim_blob(
    names: List[str],
    poses: Dict[str, Tuple[List[float], List[float], List[float]]],
    keyframes: List[Tuple[str, float, List[float]]],
    sound_events: Optional[List[Tuple[int, float]]] = None,
    additive: bool = False,
) -> bytes:
    states = []
    for name in names:
        p, r, s = poses[name]
        if additive:
            states.append(RawBoneInitialState.from_uncompressed([0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 1.0], [0.0, 0.0, 0.0]))
        else:
            states.append(RawBoneInitialState.from_uncompressed(p, r, s))
    entries = []
    for bname, t_sec, pos_val in keyframes:
        bidx = names.index(bname)
        raw = bytearray(struct.pack("<HI4f", 4, bidx, t_sec, pos_val[0], pos_val[1], pos_val[2]))
        # note subtype=4 writes 2+4+4+12 = 22 bytes: <HI4f is 2+4+16 = 22 bytes!
        entries.append((0, 4, bidx, raw))
    if sound_events:
        for evt_id, t_sec in sound_events:
            raw = bytearray(struct.pack("<HIf", 2, evt_id, t_sec))
            entries.append((0, 2, None, raw))
    anim = AnimationAsset(0, len(names), 1.0, 0, b"", b"", 1, states, b"", entries, additive)
    return anim.to_bytes()


def _pack_patch(records: List[Tuple[int, int, bytes]]) -> bytes:
    by_type: Dict[int, int] = {}
    for _, tid, _ in records:
        by_type[tid] = by_type.get(tid, 0) + 1
    type_tbl = bytearray()
    for tid, cnt in by_type.items():
        type_tbl.extend(struct.pack("<QQQII", 0, tid, cnt, 16, 64))
    hdr72 = struct.pack("<4I", PATCH_MAGIC, len(by_type), len(records), 0) + bytearray(56)
    recs = [
        PatchRecord(fid, tid, 0, 0, 0, 0, 0, len(blob), 0, 0, 16, 64, i + 1, blob)
        for i, (fid, tid, blob) in enumerate(records)
    ]
    return PatchArchive(hdr72, bytes(type_tbl), recs).to_bytes()


def _create_fake_game_dir(root: Path) -> Path:
    data_dir = root / "data"
    data_dir.mkdir(parents=True)
    new_poses = dict(OLD_POSES)
    new_poses["utility_slot"] = NEW_EXTRA_POSE

    pkg_name = "9ba626afa44a3aa3"
    pkg_bytes = _pack_patch(
        [
            (FAKE_UNIT_ID, UNIT_TYPE, _build_unit_blob(FAKE_BONES_ID, FAKE_SM_ID, NEW_NAMES, new_poses)),
            (FAKE_BONES_ID, BONES_TYPE, _build_bones_blob(NEW_NAMES)),
            (
                FAKE_SM_ID,
                SM_TYPE,
                _build_sm_blob(
                    [FAKE_ANIM_NORM_ID, FAKE_ANIM_ADD_ID],
                    [1.0, 0.5, 0.0, 1.0, 1.0, 0.2],
                    [1, 4],
                    unk02_blob=_build_hkik_blob((4, 1, 4, 5), (3, 4, 5, -1)),
                ),
            ),
            (FAKE_ANIM_NORM_ID, ANIM_TYPE, _build_anim_blob(NEW_NAMES, new_poses, [("l_arm", 0.5, [0.3, 1.4, 0.2])], [(0xABCDEF01, 0.25)])),
            (FAKE_ANIM_ADD_ID, ANIM_TYPE, _build_anim_blob(NEW_NAMES, new_poses, [("r_arm", 0.2, [0.1, 0.0, 0.0])], additive=True)),
        ]
    )
    (data_dir / pkg_name).write_bytes(pkg_bytes)
    # bundle_database.data with num_packages=1 (\x17-padded 0x33-byte slot)
    bd = bytearray([0x17] * (0x10 + 0x33))
    bd[:0x10] = bytearray(0x10)
    struct.pack_into("<II", bd, 0, 1, 1)
    bd[0x10 : 0x10 + len(pkg_name)] = pkg_name.encode("ascii")
    (data_dir / "bundle_database.data").write_bytes(bytes(bd))
    return data_dir


class PortableFixerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.td = Path(self._tmp.name)
        self.game_data = _create_fake_game_dir(self.td / "game")
        self.gi = GameIndex(self.game_data, force_rebuild=True, lang="en")
        self.snaps = BoneSnapshotStore(self.td / "snaps.json")
        self.snaps.add_bones_record(f"{FAKE_BONES_ID:016x}", OLD_NAMES, tag="old_5bone")
        self.old_norm_anim = _build_anim_blob(OLD_NAMES, OLD_POSES, [("l_arm", 0.5, [0.3, 1.4, 0.2]), ("head", 0.8, [0.0, 1.8, 0.0])], [(0xABCDEF01, 0.25)])
        self.old_add_anim = _build_anim_blob(OLD_NAMES, OLD_POSES, [("r_arm", 0.2, [0.1, 0.0, 0.0])], additive=True)
        self.old_sm = _build_sm_blob([FAKE_ANIM_NORM_ID, FAKE_ANIM_ADD_ID], [1.0, 0.5, 1.0, 1.0, 0.2], [1, 3])
        self.old_patch = _pack_patch(
            [
                (FAKE_SM_ID, SM_TYPE, self.old_sm),
                (FAKE_ANIM_NORM_ID, ANIM_TYPE, self.old_norm_anim),
                (FAKE_ANIM_ADD_ID, ANIM_TYPE, self.old_add_anim),
            ]
        )

    def tearDown(self) -> None:
        self.gi.close()
        self._tmp.cleanup()

    def test_shipped_snapshot_seed(self) -> None:
        shipped = BoneSnapshotStore()
        v90 = shipped.find_variants("4d1c334d294dfa97", 90)
        v91 = shipped.find_variants("4d1c334d294dfa97", 91)
        self.assertTrue(len(v90) >= 1 and v90[0].num_bones == 90)
        self.assertTrue(len(v91) >= 1 and v91[0].num_bones == 91)

    def test_dry_run_fix_and_idempotence(self) -> None:
        mod_dir = self.td / "mod"
        mod_dir.mkdir()
        p = mod_dir / "9ba626afa44a3aa3.patch_0"
        p.write_bytes(self.old_patch)
        bdir = self.td / "backups"

        r_chk = fix_targets([mod_dir], self.gi, self.snaps, dry_run=True, backup_root=bdir, lang="en")
        self.assertEqual(r_chk[0].status, "NEEDS_FIX")
        self.assertEqual(r_chk[0].fixed_anims, 2)
        self.assertEqual(r_chk[0].fixed_sms, 1)
        self.assertEqual(p.read_bytes(), self.old_patch)

        r_fix = fix_targets([mod_dir], self.gi, self.snaps, dry_run=False, backup_root=bdir, lang="en")
        self.assertEqual(r_fix[0].status, "FIXED")
        self.assertIsNotNone(r_fix[0].backup_path)
        self.assertEqual(Path(r_fix[0].backup_path).read_bytes(), self.old_patch)

        pa = PatchArchive.from_bytes(p.read_bytes())
        sm_fixed = StateMachineAsset(pa.records[0].payload)
        self.assertEqual(len(sm_fixed.blend_masks[0]), 6)
        # utility_slot(2) copied 0.0 from vanilla SM, l_arm(old 2)->4 weight=1.0, r_arm(old 3)->3 weight=1.0
        self.assertEqual([round(x, 3) for x in sm_fixed.blend_masks[0]], [1.0, 0.5, 0.0, 1.0, 1.0, 0.2])
        # r_arm(old 3) remapped to 3 -> ragdoll indices [1, 3]
        self.assertEqual([r[0] for r in sm_fixed.ragdolls], [1, 3])

        norm_fixed = AnimationAsset.from_bytes(pa.records[1].payload)
        self.assertEqual(norm_fixed.bone_count, 6)
        self.assertEqual(norm_fixed.file_size, len(pa.records[1].payload))
        # Check keyframes: l_arm -> new idx 4, head -> new idx 5, sound preserved intact!
        self.assertEqual(norm_fixed.entries[0][2], NEW_NAMES.index("l_arm"))
        self.assertEqual(norm_fixed.entries[1][2], NEW_NAMES.index("head"))
        self.assertEqual(norm_fixed.entries[2][1], 2)
        # Check rest pose injected for utility_slot (idx 2)
        pos2, _, scale2 = norm_fixed.initial_states[2].decode_pose()
        self.assertAlmostEqual(pos2[0], 0.15, places=4)
        self.assertEqual(scale2, [1.0, 1.0, 1.0])

        add_fixed = AnimationAsset.from_bytes(pa.records[2].payload)
        self.assertEqual(add_fixed.bone_count, 6)
        _, _, scale_add2 = add_fixed.initial_states[2].decode_pose()
        self.assertEqual(scale_add2, [0.0, 0.0, 0.0])

        # Second check should report OK
        r_again = fix_targets([mod_dir], self.gi, self.snaps, dry_run=True, backup_root=bdir, lang="zh")
        self.assertEqual(r_again[0].status, "OK")
        self.assertEqual(r_again[0].fixed_anims, 0)

    def test_zip_repack_and_heuristic_fallback(self) -> None:
        zpath = self.td / "sample_mod.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("pkg/9ba626afa44a3aa3.patch_0", self.old_patch)
            zf.writestr("pkg/info.txt", "hello")

        empty_snaps = BoneSnapshotStore(self.td / "empty_snaps.json")
        reps = fix_targets([zpath], self.gi, empty_snaps, dry_run=False, backup_root=self.td / "bk", lang="en")
        self.assertEqual(reps[0].status, "FIXED")
        out_zip = Path(reps[0].output_path)
        self.assertTrue(out_zip.name.endswith("_fixed.zip"))
        with zipfile.ZipFile(out_zip, "r") as zf:
            self.assertEqual(zf.read("pkg/info.txt"), b"hello")
            pa = PatchArchive.from_bytes(zf.read("pkg/9ba626afa44a3aa3.patch_0"))
            self.assertEqual(AnimationAsset.from_bytes(pa.records[1].payload).bone_count, 6)

    def test_custom_bones_guard(self) -> None:
        cust_patch = _pack_patch(
            [
                (FAKE_BONES_ID, BONES_TYPE, _build_bones_blob(OLD_NAMES)),
                (FAKE_ANIM_NORM_ID, ANIM_TYPE, self.old_norm_anim),
            ]
        )
        rep, out = process_patch_bytes(cust_patch, "guard", self.gi, self.snaps, lang="en")
        self.assertEqual(rep.status, "WARNING")
        self.assertIsNone(out)
        self.assertTrue(any("custom overridden .bones" in w for w in rep.warnings))

    def test_i18n_and_cli_bilingual(self) -> None:
        en_txt = tr("gui.btn.fix", lang="en")
        zh_txt = tr("gui.btn.fix", lang="zh")
        self.assertNotEqual(en_txt, zh_txt)
        p_en = build_parser("en")
        p_zh = build_parser("zh")
        self.assertIn("Check", p_en.format_help())
        self.assertIn("仅检测", p_zh.format_help())
        rep_txt = format_report(
            process_patch_bytes(self.old_patch, "lbl", self.gi, self.snaps, dry_run=True, lang="en")[0], lang="en"
        )
        self.assertIn("[NEEDS FIX]", rep_txt)

    def test_gui_smoke_and_lang_toggle(self) -> None:
        if os.name != "nt" and not os.environ.get("DISPLAY"):
            self.skipTest("No X display in headless Linux CI")
        try:
            from hd2_anim_fixer.gui import AnimFixerGUI
        except Exception as exc:
            self.skipTest(f"Tkinter unavailable: {exc}")
        gui = AnimFixerGUI(game_data=self.game_data, lang="en")
        self.assertIn("Fix", gui.btn_fix.cget("text"))
        gui._toggle_lang()
        self.assertEqual(gui.lang, "zh")
        self.assertIn("修复", gui.btn_fix.cget("text"))
        if os.name == "nt":
            self.assertIsNotNone(gui._drag_hook._orig_wndproc)
            self.assertGreaterEqual(len(gui._drag_hook._orig_wndprocs), 4)
            import ctypes
            from ctypes import wintypes

            u32 = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            u32.PostMessageW.restype = wintypes.BOOL
            k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
            k32.GlobalAlloc.restype = wintypes.HGLOBAL
            k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
            k32.GlobalLock.restype = ctypes.c_void_p
            k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]

            def _send_drop(hwnd: int, path: Path) -> None:
                blob = struct.pack("<Iiiii", 20, 0, 0, 0, 1) + str(path).encode("utf-16le") + b"\x00\x00\x00\x00"
                hmem = k32.GlobalAlloc(0x0042, len(blob))
                ptr = k32.GlobalLock(hmem)
                ctypes.memmove(ptr, blob, len(blob))
                k32.GlobalUnlock(hmem)
                u32.PostMessageW(hwnd, 0x0233, hmem, 0)

            d1 = self.td / "drop_dir_1"
            d2 = self.td / "drop_dir_2"
            d1.mkdir()
            d2.mkdir()
            _send_drop(gui.root.winfo_id(), d1)
            _send_drop(gui.lbl_drop_hint.winfo_id(), d2)
            gui.root.after(150, gui.root.destroy)
            gui.run()
            self.assertEqual(gui.targets, [d1.resolve(), d2.resolve()])
            return
        gui.root.after(100, gui.root.destroy)
        gui.run()

    def test_frozen_gui_drag_drop_routing(self) -> None:
        import hd2_anim_fixer.cli as cli_mod
        import hd2_anim_fixer.gui as gui_mod

        called = {}

        def _fake_launch_gui(initial_paths=None, game_data=None, lang=None):
            called["initial_paths"] = initial_paths
            called["lang"] = lang

        orig_frozen = getattr(sys, "frozen", None)
        orig_out, orig_err = sys.stdout, sys.stderr
        orig_launch = gui_mod.launch_gui
        try:
            sys.frozen = True
            sys.stdout = None
            sys.stderr = None
            gui_mod.launch_gui = _fake_launch_gui
            rc = cli_mod.main(["--lang", "zh", "D:/Mods/SampleMod"])
            self.assertEqual(rc, 0)
            self.assertEqual(called["initial_paths"], [Path("D:/Mods/SampleMod")])
            self.assertEqual(called["lang"], "zh")
        finally:
            if orig_frozen is None:
                if hasattr(sys, "frozen"):
                    delattr(sys, "frozen")
            else:
                sys.frozen = orig_frozen
            sys.stdout = orig_out
            sys.stderr = orig_err
            gui_mod.launch_gui = orig_launch

    def test_sm_hkik_and_stale_ik_repair(self) -> None:
        # 1. Fresh pre-update SM with old IK chains (l_arm=2, r_arm=3, head=4) + var_idx=4 in type0
        new_poses = dict(OLD_POSES)
        new_poses["utility_slot"] = NEW_EXTRA_POSE
        # var_idx=4 must NOT be treated as head(4) in type=0! Bones at 0x12..0x16 are (pelvis=1, l_arm=2, head=4) -> (1, 4, 5)
        old_hkik = _build_hkik_blob((4, 1, 2, 4), (3, 2, 4, -1))
        fresh_old_sm = _build_sm_blob([FAKE_ANIM_NORM_ID, FAKE_ANIM_ADD_ID], [1.0, 0.5, 1.0, 1.0, 0.2], [1, 2], unk02_blob=old_hkik)
        fresh_patch = _pack_patch([(FAKE_SM_ID, SM_TYPE, fresh_old_sm), (FAKE_ANIM_NORM_ID, ANIM_TYPE, self.old_norm_anim)])

        rep, fixed_bytes = process_patch_bytes(fresh_patch, "fresh_ik", self.gi, self.snaps, dry_run=False, lang="en")
        self.assertEqual(rep.status, "FIXED")
        self.assertEqual(rep.fixed_sms, 1)
        pa = PatchArchive.from_bytes(fixed_bytes)
        sm_fixed = StateMachineAsset(pa.records[0].payload)
        self.assertEqual([r[0] for r in sm_fixed.ragdolls], [1, 4])
        parsed_ik = StateMachineAsset._parse_unk02_ik_entries(sm_fixed.unk02_blob)
        self.assertEqual(parsed_ik[0][4], [1, 4, 5])
        # Verify var_idx (0x10) stayed 4!
        self.assertEqual(struct.unpack_from("<h", sm_fixed.unk02_blob, parsed_ik[0][0] + 0x10)[0], 4)
        self.assertEqual(parsed_ik[1][4], [3, 4, 5, -1])

        # 2. Simulate partially-patched v1.1.0 SM: BlendMasks=6, Ragdolls=[1,4] ALREADY updated, ONLY unk02 HKIK is stale!
        stale_sm = _build_sm_blob([FAKE_ANIM_NORM_ID, FAKE_ANIM_ADD_ID], [1.0, 0.5, 0.0, 1.0, 1.0, 0.2], [1, 4], unk02_blob=old_hkik)
        new_anim = _build_anim_blob(NEW_NAMES, new_poses, [("l_arm", 0.5, [0.3, 1.4, 0.2])])
        stale_patch = _pack_patch([(FAKE_SM_ID, SM_TYPE, stale_sm), (FAKE_ANIM_NORM_ID, ANIM_TYPE, new_anim)])

        chk_rep, chk_bytes = process_patch_bytes(stale_patch, "stale_ik", self.gi, self.snaps, dry_run=True, lang="en")
        self.assertEqual(chk_rep.status, "NEEDS_FIX")
        self.assertEqual(chk_rep.fixed_sms, 1)
        self.assertIsNone(chk_bytes)

        fix_rep, healed_bytes = process_patch_bytes(stale_patch, "stale_ik", self.gi, self.snaps, dry_run=False, lang="en")
        self.assertEqual(fix_rep.status, "FIXED")
        self.assertEqual(fix_rep.fixed_sms, 1)
        pa2 = PatchArchive.from_bytes(healed_bytes)
        sm_healed = StateMachineAsset(pa2.records[0].payload)
        # Ragdolls must NOT be double-remapped! Still [1, 4], NOT [1, 5]!
        self.assertEqual([r[0] for r in sm_healed.ragdolls], [1, 4])
        parsed_healed_ik = StateMachineAsset._parse_unk02_ik_entries(sm_healed.unk02_blob)
        self.assertEqual(parsed_healed_ik[0][4], [1, 4, 5])
        self.assertEqual(parsed_healed_ik[1][4], [3, 4, 5, -1])

        # 3. Third pass must be strictly idempotent (OK)
        ok_rep, ok_bytes = process_patch_bytes(healed_bytes, "healed_ik", self.gi, self.snaps, dry_run=True, lang="en")
        self.assertEqual(ok_rep.status, "OK")
        self.assertIsNone(ok_bytes)


if __name__ == "__main__":
    unittest.main(verbosity=2)
