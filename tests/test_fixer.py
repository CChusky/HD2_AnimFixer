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
from hd2_anim_fixer.fixer import fix_targets, process_patch_bundle, process_patch_bytes
from hd2_anim_fixer.game_index import BoneSnapshotStore, GameIndex
from hd2_anim_fixer.i18n import tr
from hd2_anim_fixer.stingray import (
    ANIM_TYPE,
    BONES_TYPE,
    CHA_AVATAR_ID,
    PATCH_MAGIC,
    SM_TYPE,
    UNIT_TYPE,
    AnimationAsset,
    BonesData,
    PatchArchive,
    PatchRecord,
    RawBoneInitialState,
    StateMachineAsset,
    UnitTocFile,
    encode_packed_oct_norm,
    mat4_inv,
    mat4_max_diff,
    mat4_mul,
    mat4_to_st,
    mat4_transform_point,
    murmur32_hash,
    st_to_mat4,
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
            gui.root.update_idletasks()
            _send_drop(gui.root.winfo_id(), d1)
            _send_drop(gui.lbl_drop_hint.winfo_id(), d2)
            gui.root.after(350, gui.root.destroy)
            gui.run()
            self.assertEqual(gui.targets, [d1.resolve(), d2.resolve()])
            return
        gui.root.after(100, gui.root.destroy)
        gui.run()

    def test_frozen_gui_drag_drop_routing(self) -> None:
        import hd2_anim_fixer.cli as cli_mod
        import hd2_anim_fixer.gui as gui_mod

        called = {}

        def _fake_launch_gui(initial_paths=None, game_data=None, lang=None, reverse=False):
            called["initial_paths"] = initial_paths
            called["lang"] = lang
            called["reverse"] = reverse

        orig_frozen = getattr(sys, "frozen", None)
        orig_out, orig_err = sys.stdout, sys.stderr
        orig_launch = gui_mod.launch_gui
        try:
            sys.frozen = True
            sys.stdout = None
            sys.stderr = None
            gui_mod.launch_gui = _fake_launch_gui
            rc = cli_mod.main(["--lang", "zh", "--reverse", "D:/Mods/SampleMod"])
            self.assertEqual(rc, 0)
            self.assertEqual(called["initial_paths"], [Path("D:/Mods/SampleMod")])
            self.assertEqual(called["lang"], "zh")
            self.assertTrue(called["reverse"])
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

    def test_shipped_snapshot_reverse_91_to_90_and_overrides(self) -> None:
        shipped = BoneSnapshotStore()
        rev_cands = shipped.find_reverse_target_variants("4d1c334d294dfa97", 91)
        self.assertTrue(len(rev_cands) >= 1)
        self.assertEqual(rev_cands[0].num_bones, 90)
        self.assertNotIn("attach_utility_slot", rev_cands[0].bone_names)
        ov = shipped.find_unit_node_overrides("4d1c334d294dfa97", 90)
        self.assertEqual(len(ov), 19)
        cam_h = murmur32_hash("attach_cam_1")
        self.assertIn(cam_h, ov)
        self.assertAlmostEqual(ov[cam_h][0][13], 1.0, places=5)

    def test_reverse_animation_sm_and_roundtrip(self) -> None:
        new_poses = dict(OLD_POSES)
        new_poses["utility_slot"] = NEW_EXTRA_POSE
        new_hkik = _build_hkik_blob((4, 1, 4, 5), (3, 4, 5, -1))
        new_sm = _build_sm_blob([FAKE_ANIM_NORM_ID, FAKE_ANIM_ADD_ID], [1.0, 0.5, 0.0, 1.0, 1.0, 0.2], [1, 2, 4], unk02_blob=new_hkik)
        new_norm = _build_anim_blob(
            NEW_NAMES,
            new_poses,
            [("l_arm", 0.5, [0.3, 1.4, 0.2]), ("utility_slot", 0.6, [0.1, 0.2, 0.3]), ("head", 0.8, [0.0, 1.8, 0.0])],
            [(0xABCDEF01, 0.25)],
        )
        new_add = _build_anim_blob(NEW_NAMES, new_poses, [("r_arm", 0.2, [0.1, 0.0, 0.0])], additive=True)
        new_patch = _pack_patch([(FAKE_SM_ID, SM_TYPE, new_sm), (FAKE_ANIM_NORM_ID, ANIM_TYPE, new_norm), (FAKE_ANIM_ADD_ID, ANIM_TYPE, new_add)])

        # Dry-run reverse check
        r_chk, c_out = process_patch_bytes(new_patch, "rev_chk", self.gi, self.snaps, dry_run=True, reverse=True, lang="en")
        self.assertEqual(r_chk.status, "NEEDS_FIX")
        self.assertEqual(r_chk.fixed_anims, 2)
        self.assertEqual(r_chk.fixed_sms, 1)
        self.assertIsNone(c_out)

        # Apply reverse downgrade (new 6-bone -> old 5-bone)
        r_rev, rev_bytes = process_patch_bytes(new_patch, "rev_fix", self.gi, self.snaps, dry_run=False, reverse=True, lang="en")
        self.assertEqual(r_rev.status, "FIXED")
        self.assertEqual(r_rev.fixed_anims, 2)
        self.assertEqual(r_rev.fixed_sms, 1)

        pa_rev = PatchArchive.from_bytes(rev_bytes)
        sm_rev = StateMachineAsset(pa_rev.records[0].payload)
        self.assertEqual(len(sm_rev.blend_masks[0]), 5)
        self.assertEqual([round(x, 3) for x in sm_rev.blend_masks[0]], [1.0, 0.5, 1.0, 1.0, 0.2])
        # utility_slot ragdoll (2) dropped; r_arm (4) -> 2, chest (1) -> 1
        self.assertEqual([r[0] for r in sm_rev.ragdolls], [1, 2])
        parsed_ik = StateMachineAsset._parse_unk02_ik_entries(sm_rev.unk02_blob)
        self.assertEqual(parsed_ik[0][4], [1, 2, 4])
        self.assertEqual(parsed_ik[1][4], [3, 2, 4, -1])

        anim_rev = AnimationAsset.from_bytes(pa_rev.records[1].payload)
        self.assertEqual(anim_rev.bone_count, 5)
        # utility_slot keyframe dropped; l_arm->2, head->4, sound preserved
        self.assertEqual([e[2] for e in anim_rev.entries], [OLD_NAMES.index("l_arm"), OLD_NAMES.index("head"), None])
        add_rev = AnimationAsset.from_bytes(pa_rev.records[2].payload)
        self.assertEqual(add_rev.bone_count, 5)

        # Idempotent re-check in reverse mode -> OK
        r_rev2, rev2_out = process_patch_bytes(rev_bytes, "rev_idemp", self.gi, self.snaps, dry_run=True, reverse=True, lang="zh")
        self.assertEqual(r_rev2.status, "OK")
        self.assertIsNone(rev2_out)

        # Round-trip back via forward mode -> restores 6-bone layout cleanly
        r_fwd, fwd_bytes = process_patch_bytes(rev_bytes, "rev_then_fwd", self.gi, self.snaps, dry_run=False, reverse=False, lang="en")
        self.assertEqual(r_fwd.status, "FIXED")
        pa_fwd = PatchArchive.from_bytes(fwd_bytes)
        self.assertEqual(AnimationAsset.from_bytes(pa_fwd.records[1].payload).bone_count, 6)
        self.assertEqual(len(StateMachineAsset(pa_fwd.records[0].payload).blend_masks[0]), 6)

    def test_reverse_stale_ik_custom_guard_and_zip(self) -> None:
        new_poses = dict(OLD_POSES)
        new_poses["utility_slot"] = NEW_EXTRA_POSE
        new_hkik = _build_hkik_blob((4, 1, 4, 5), (3, 4, 5, -1))
        stale_rev_sm = _build_sm_blob([FAKE_ANIM_NORM_ID, FAKE_ANIM_ADD_ID], [1.0, 0.5, 1.0, 1.0, 0.2], [1, 2], unk02_blob=new_hkik)
        stale_patch = _pack_patch([(FAKE_SM_ID, SM_TYPE, stale_rev_sm), (FAKE_ANIM_NORM_ID, ANIM_TYPE, self.old_norm_anim)])

        rep, healed = process_patch_bytes(stale_patch, "rev_stale_ik", self.gi, self.snaps, dry_run=False, reverse=True, lang="en")
        self.assertEqual(rep.status, "FIXED")
        sm_healed = StateMachineAsset(PatchArchive.from_bytes(healed).records[0].payload)
        self.assertEqual([r[0] for r in sm_healed.ragdolls], [1, 2])
        parsed_ik = StateMachineAsset._parse_unk02_ik_entries(sm_healed.unk02_blob)
        self.assertEqual(parsed_ik[0][4], [1, 2, 4])
        self.assertEqual(parsed_ik[1][4], [3, 2, 4, -1])
        self.assertEqual(process_patch_bytes(healed, "rev_stale_ok", self.gi, self.snaps, dry_run=True, reverse=True, lang="en")[0].status, "OK")

        # Custom .bones guard in reverse mode
        new_anim = _build_anim_blob(NEW_NAMES, new_poses, [("l_arm", 0.5, [0.3, 1.4, 0.2])])
        cust_new_patch = _pack_patch([(FAKE_BONES_ID, BONES_TYPE, _build_bones_blob(NEW_NAMES)), (FAKE_ANIM_NORM_ID, ANIM_TYPE, new_anim)])
        g_rep, g_out = process_patch_bytes(cust_new_patch, "rev_guard", self.gi, self.snaps, reverse=True, lang="en")
        self.assertEqual(g_rep.status, "WARNING")
        self.assertIsNone(g_out)

        # Reverse ZIP produces *_reversed.zip & CLI flag works
        zpath = self.td / "sample_rev.zip"
        new_sm = _build_sm_blob([FAKE_ANIM_NORM_ID], [1.0, 0.5, 0.0, 1.0, 1.0, 0.2], [1, 4], unk02_blob=new_hkik)
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("pkg/9ba626afa44a3aa3.patch_0", _pack_patch([(FAKE_SM_ID, SM_TYPE, new_sm), (FAKE_ANIM_NORM_ID, ANIM_TYPE, new_anim)]))
        zreps = fix_targets([zpath], self.gi, self.snaps, dry_run=False, backup_root=self.td / "bk", reverse=True, lang="en")
        self.assertEqual(zreps[0].status, "FIXED")
        zout = Path(zreps[0].output_path)
        self.assertEqual(zout.name, "sample_rev_reversed.zip")
        self.assertTrue(build_parser("en").parse_args(["--reverse", str(zpath)]).reverse)
        self.assertIn("Reverse", build_parser("en").format_help())
        self.assertIn("反向", build_parser("zh").format_help())

        if os.name == "nt" or os.environ.get("DISPLAY"):
            try:
                from hd2_anim_fixer.gui import AnimFixerGUI
                gui = AnimFixerGUI(game_data=self.game_data, lang="en", reverse=True)
                try:
                    self.assertTrue(gui._is_reverse())
                    self.assertIn("Reverse", gui.btn_fix.cget("text"))
                    gui.direction_var.set("forward")
                    gui._apply_lang()
                    self.assertFalse(gui._is_reverse())
                    self.assertIn("Fix", gui.btn_fix.cget("text"))
                finally:
                    gui.root.destroy()
            except Exception:
                pass


def _build_full_unit_with_gpu(
    node_specs: List[Tuple[str, int, Tuple[float, float, float], Tuple[float, float, float]]],
    mesh_specs: List[Tuple[int, int, int, int]],  # (mesh_id, tr_idx, lod_idx, nverts)
    bone_real_indices: List[int],
    raw_verts_per_mesh: List[List[Tuple[Tuple[float, float, float], Tuple[float, float, float]]]],
    *,
    bones_ref: int = 0,
    sm_ref: int = 0,
) -> Tuple[bytes, bytes]:
    """Build a synthetic Stingray .unit TOC (with StreamInfo/MeshInfo/BoneInfo) + GPU vertex buffer."""
    ntr = len(node_specs)
    # Header (0x80)
    light_off = 0x80
    lod_off = light_off + 16
    tr_off = lod_off + 16  # 16B lod_group_blob
    tr_sz = 16 + 136 * ntr
    tr_end = ((tr_off + tr_sz + 15) // 16) * 16
    bi_off = tr_end

    def _m16_from_pos_scale(pos, scale):
        return (
            scale[0], 0.0, 0.0, 0.0,
            0.0, scale[1], 0.0, 0.0,
            0.0, 0.0, scale[2], 0.0,
            pos[0], pos[1], pos[2], 1.0,
        )

    matrices = [_m16_from_pos_scale(pos, scl) for _, _, pos, scl in node_specs]
    # Build BoneInfo blocks (one per lod >= 0)
    lods = sorted({m[2] for m in mesh_specs if m[2] >= 0})
    bi_blocks = []
    for lod in lods:
        mi_for_lod = next(m for m in mesh_specs if m[2] == lod)
        m_mesh = st_to_mat4(matrices[mi_for_lod[1]])
        nb = len(bone_real_indices)
        b_v16s = []
        for bti in bone_real_indices:
            m_bone = st_to_mat4(matrices[bti])
            b_v16s.append(mat4_to_st(mat4_mul(mat4_inv(m_bone), m_mesh)))
        buf = bytearray(struct.pack("<4I", nb, 16, 16 + 64 * nb, 16 + 64 * nb + 4 * nb))
        for v16 in b_v16s:
            buf.extend(struct.pack("<16f", *v16))
        if nb:
            buf.extend(struct.pack(f"<{nb}I", *bone_real_indices))
        buf.extend(struct.pack("<III", 1, 12, nb))
        if nb:
            buf.extend(struct.pack(f"<{nb}I", *range(nb)))
        bi_blocks.append(bytes(buf))

    bi_hdr_sz = 4 + 4 * len(bi_blocks)
    bi_body = bytearray()
    bi_offs = []
    for blk in bi_blocks:
        bi_offs.append(bi_hdr_sz + len(bi_body))
        bi_body.extend(blk)
    bi_sec_end = ((bi_off + bi_hdr_sz + len(bi_body) + 15) // 16) * 16
    si_off = bi_sec_end

    # StreamInfo + MeshInfo + Materials (only when mesh_specs is non-empty)
    gpu = bytearray()
    if mesh_specs:
        v_offsets = []
        cur_v = 0
        for mesh_idx, (_, _, _, nv) in enumerate(mesh_specs):
            v_offsets.append(cur_v)
            for p, nrm in raw_verts_per_mesh[mesh_idx]:
                gpu.extend(struct.pack("<4B", 255, 255, 255, 255))
                gpu.extend(struct.pack("<3f", *p))
                gpu.extend(struct.pack("<I", encode_packed_oct_norm(*nrm)))
            cur_v += nv

        stride = 20
        vb_sz = len(gpu)
        si_blk = bytearray(432)
        struct.pack_into("<IIIQ", si_blk, 8, 5, 4, 0, 0)
        struct.pack_into("<IIIQ", si_blk, 28, 0, 2, 0, 0)
        struct.pack_into("<IIIQ", si_blk, 48, 1, 30, 0, 0)
        struct.pack_into("<Q", si_blk, 328, 3)
        struct.pack_into("<QQIIQQ", si_blk, 336, 1, 0, cur_v, stride, 0, 0)
        struct.pack_into("<4I", si_blk, 416, 0, vb_sz, vb_sz, 0)
        si_sec = struct.pack("<IIII", 1, 16, mesh_specs[0][0], 0) + bytes(si_blk)
        mi_off = si_off + len(si_sec)

        nm = len(mesh_specs)
        mi_hdr_sz = 4 + 4 * nm + 4 * nm
        mi_body = bytearray()
        mi_offs = []
        for idx, (mid, ti, lod, nv) in enumerate(mesh_specs):
            mi_offs.append(mi_hdr_sz + len(mi_body))
            m_blk = bytearray(128 + 4 + 24)
            struct.pack_into("<I", m_blk, 40, mid)
            struct.pack_into("<IIiI", m_blk, 48, ti, 0, lod, 0)
            struct.pack_into("<IIQII", m_blk, 104, 1, 128, 0, 1, 132)
            struct.pack_into("<I", m_blk, 128, 155175220)
            struct.pack_into("<6I", m_blk, 132, 0, v_offsets[idx], nv, 0, 0, 0)
            mi_body.extend(m_blk)

        mi_sec = struct.pack(f"<I{nm}I{nm}I", nm, *mi_offs, *[m[0] for m in mesh_specs]) + bytes(mi_body)
        mat_off = mi_off + len(mi_sec)
        mat_sec = struct.pack("<IIQ", 1, 155175220, 0x12345678)
        end_off = mat_off + len(mat_sec)
    else:
        si_off = 0
        si_sec = b""
        mi_off = 0
        mi_sec = b""
        mat_off = 0
        mat_sec = b""
        nm = 0
        end_off = bi_sec_end

    toc = bytearray(end_off + 8)
    struct.pack_into("<QQQQQII", toc, 0, 0, bones_ref, 0, 0, sm_ref, 0, 10800438)
    struct.pack_into("<5I", toc, 0x30, lod_off, tr_off, light_off, 0, 0)
    struct.pack_into("<7I", toc, 0x4C, 0, 0, 0, bi_off, si_off, end_off, mi_off)
    struct.pack_into("<QI", toc, 0x68, 0, mat_off)

    # TransformInfo
    struct.pack_into("<I", toc, tr_off, ntr)
    for i, (name, par, pos, scl) in enumerate(node_specs):
        pmat = st_to_mat4(matrices[par]) if par != i else [[1.0 if r == c else 0.0 for c in range(4)] for r in range(4)]
        loc_m = mat4_mul(mat4_inv(pmat), st_to_mat4(matrices[i]))
        lt = (
            loc_m[0][0], loc_m[1][0], loc_m[2][0],
            loc_m[0][1], loc_m[1][1], loc_m[2][1],
            loc_m[0][2], loc_m[1][2], loc_m[2][2],
            loc_m[0][3], loc_m[1][3], loc_m[2][3],
            scl[0], scl[1], scl[2], 0.0,
        )
        struct.pack_into("<16f", toc, tr_off + 16 + 64 * i, *lt)
        struct.pack_into("<16f", toc, tr_off + 16 + 64 * ntr + 64 * i, *matrices[i])
        struct.pack_into("<HH", toc, tr_off + 16 + 128 * ntr + 4 * i, 1 if i > 0 else 0, par)
        struct.pack_into("<I", toc, tr_off + 16 + 132 * ntr + 4 * i, murmur32_hash(name))

    struct.pack_into(f"<I{len(bi_offs)}I", toc, bi_off, len(bi_blocks), *bi_offs)
    toc[bi_off + bi_hdr_sz : bi_off + bi_hdr_sz + len(bi_body)] = bi_body
    if mesh_specs:
        toc[si_off : si_off + len(si_sec)] = si_sec
        toc[mi_off : mi_off + len(mi_sec)] = mi_sec
        toc[mat_off : mat_off + len(mat_sec)] = mat_sec
    struct.pack_into("<Q", toc, end_off, nm)
    return bytes(toc), bytes(gpu)


class Unit55AndOriginTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.td = Path(self._tmp.name)
        self.game_data = self.td / "game" / "data"
        self.game_data.mkdir(parents=True)

        # Build synthetic 90-bone-like (>=82 nodes) cha_avatar (new=86 bones with attach_utility_slot)
        self.old_cha_nodes = [
            ("StingrayEntityRoot", 0, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("FbxAxisSystem_ConvertNode", 0, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("cha_avatar", 1, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("skeleton", 2, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("root", 3, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("spine1", 4, (0.0, 0.0, 1.0), (1.0, 1.0, 1.0)),
            ("l_hand", 5, (-0.65, 0.14, 1.21), (1.0, 1.0, 1.0)),
        ] + [(f"extra_bone_{k}", 4, (0.01 * k, 0.0, 0.5), (1.0, 1.0, 1.0)) for k in range(79)]

        self.new_cha_nodes = list(self.old_cha_nodes)
        # Insert attach_utility_slot under spine1 (idx=5) and shift l_hand!
        self.new_cha_nodes[6] = ("l_hand", 5, (-0.66, 0.15, 1.22), (1.0, 1.0, 1.0))
        self.new_cha_nodes.insert(6, ("attach_utility_slot", 5, (0.04, -0.15, 1.11), (1.0, 1.0, 1.0)))
        # Fix parents after insertion
        fixed_new = []
        for idx, (nm, par, pos, scl) in enumerate(self.new_cha_nodes):
            fixed_new.append((nm, par, pos, scl))
        self.new_cha_nodes = fixed_new

        cha_toc, _ = _build_full_unit_with_gpu(self.new_cha_nodes, [], [], [])
        self.armor_unit_id = 0x5555666677778888
        van_armor_nodes = [
            ("StingrayEntityRoot", 0, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("FbxAxisSystem_ConvertNode", 0, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("game_mesh", 1, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("g_helmet", 2, (0.0, 0.0, 0.0), (100.0, 100.0, 100.0)),
        ]
        van_armor_toc, _ = _build_full_unit_with_gpu(
            van_armor_nodes,
            [(0xAABBCC01, 3, 0, 2)],
            [0],
            [[((0.0, 0.0, 0.0), (0.0, 0.0, 1.0)), ((0.01, 0.02, 0.03), (0.0, 1.0, 0.0))]],
        )
        pkg_bytes = _pack_patch([(CHA_AVATAR_ID, UNIT_TYPE, cha_toc), (self.armor_unit_id, UNIT_TYPE, van_armor_toc)])
        (self.game_data / "9ba626afa44a3aa3").write_bytes(pkg_bytes)
        bd = bytearray([0x17] * (0x10 + 0x33))
        struct.pack_into("<II", bd, 0, 1, 1)
        bd[0x10 : 0x10 + len("9ba626afa44a3aa3")] = b"9ba626afa44a3aa3"
        (self.game_data / "bundle_database.data").write_bytes(bytes(bd))
        self.gi = GameIndex(self.game_data, force_rebuild=True, lang="en")
        self.snaps = BoneSnapshotStore(self.td / "snaps.json")

    def tearDown(self) -> None:
        self.gi.close()
        self._tmp.cleanup()

    def test_unit_55_and_origin_pipeline_folder_and_zip(self) -> None:
        # Build mod unit with old 86-bone cha_avatar + shifted origin [0.0, 0.16, 1.76] & scale 100
        mod_nodes = [
            ("StingrayEntityRoot", 0, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("FbxAxisSystem_ConvertNode", 0, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("armor_test_1", 1, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("skeleton", 2, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("root", 3, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("spine1", 4, (0.0, 0.0, 1.0), (1.0, 1.0, 1.0)),
            ("l_hand", 5, (-0.65, 0.14, 1.21), (1.0, 1.0, 1.0)),
            ("g_helmet", 2, (0.0, 0.16, 1.76), (100.0, 100.0, 100.0)),
        ] + [(f"extra_bone_{k}", 4, (0.01 * k, 0.0, 0.5), (1.0, 1.0, 1.0)) for k in range(79)]
        # Verify lossless roundtrip first
        mod_verts = [((0.0, 0.0, 0.0), (0.0, 0.0, 1.0)), ((0.005, 0.002, -0.001), (0.0, 1.0, 0.0))]
        mod_toc, mod_gpu = _build_full_unit_with_gpu(mod_nodes, [(0xAABBCC01, 7, 0, 2)], [5, 6], [mod_verts])
        self.assertEqual(UnitTocFile.from_bytes(mod_toc).to_bytes(), mod_toc)

        mod_patch = _pack_patch([(self.armor_unit_id, UNIT_TYPE, mod_toc)])
        mod_dir = self.td / "mod_pack"
        mod_dir.mkdir()
        pfile = mod_dir / "9ba626afa44a3aa3.patch_0"
        gfile = mod_dir / "9ba626afa44a3aa3.patch_0.gpu_resources"
        pfile.write_bytes(mod_patch)
        gfile.write_bytes(mod_gpu)

        # Also pack into a zip
        zpath = self.td / "mod_pack.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("Armor/9ba626afa44a3aa3.patch_0", mod_patch)
            zf.writestr("Armor/9ba626afa44a3aa3.patch_0.gpu_resources", mod_gpu)

        # Missing gpu_resources guard test
        nogpu_rep, nogpu_out = process_patch_bytes(mod_patch, "nogpu", self.gi, self.snaps, dry_run=False, lang="en")
        self.assertEqual(nogpu_rep.status, "FIXED")  # 55 skeleton still updated
        self.assertTrue(any("gpu_resources" in w for w in nogpu_rep.warnings))
        self.assertEqual(nogpu_rep.fixed_origins, 0)

        # Fix folder
        bdir = self.td / "bk"
        reps = fix_targets([mod_dir], self.gi, self.snaps, dry_run=False, backup_root=bdir, lang="en")
        self.assertEqual(reps[0].status, "FIXED")
        self.assertEqual(reps[0].fixed_units, 1)
        self.assertEqual(reps[0].fixed_origins, 1)

        # Verify updated TOC + GPU world coordinates + BoneInfo inverse bind pose!
        pa = PatchArchive.from_bytes(pfile.read_bytes())
        u_fixed = UnitTocFile.from_bytes(pa.records[0].payload)
        self.assertIn(murmur32_hash("attach_utility_slot"), u_fixed.name_hashes)
        # g_helmet moved to [0, 0, 0] scale 100
        g_ti = u_fixed.mesh_infos[0].transform_index
        m_fix_mesh = st_to_mat4(u_fixed.matrices_v16[g_ti])
        self.assertAlmostEqual(m_fix_mesh[0][3], 0.0, places=5)
        self.assertAlmostEqual(m_fix_mesh[1][3], 0.0, places=5)
        self.assertAlmostEqual(m_fix_mesh[2][3], 0.0, places=5)
        # l_hand shifted to (-0.66, 0.15, 1.22)
        lh_ti = u_fixed.name_hashes.index(murmur32_hash("l_hand"))
        self.assertIn(lh_ti, u_fixed.bone_infos[0].real_indices)
        m_lh = st_to_mat4(u_fixed.matrices_v16[lh_ti])
        self.assertAlmostEqual(m_lh[0][3], -0.66, places=5)
        # Check BoneInfo[0].bones[1] == (inv(M_lh) @ M_mesh)
        expected_bi = mat4_mul(mat4_inv(m_lh), m_fix_mesh)
        self.assertLess(mat4_max_diff(st_to_mat4(u_fixed.bone_infos[0].bones_v16[1]), expected_bi), 1e-5)

        # Check world positions of shifted vertices match original world positions AND normal bytes untouched!
        orig_m = st_to_mat4(UnitTocFile.from_bytes(mod_toc).matrices_v16[7])
        new_gpu = gfile.read_bytes()
        for vi, (orig_p, _) in enumerate(mod_verts):
            w_old = mat4_transform_point(orig_m, orig_p)
            new_p = struct.unpack_from("<3f", new_gpu, vi * 20 + 4)
            w_new = mat4_transform_point(m_fix_mesh, new_p)
            for c in range(3):
                self.assertAlmostEqual(w_old[c], w_new[c], places=4)
            self.assertEqual(mod_gpu[vi * 20 + 16 : vi * 20 + 20], new_gpu[vi * 20 + 16 : vi * 20 + 20])

        # Idempotence on folder
        recheck = fix_targets([mod_dir], self.gi, self.snaps, dry_run=True, backup_root=bdir, lang="en")
        self.assertEqual(recheck[0].status, "OK")

        # Fix ZIP and verify *_fixed.zip contains patched .patch_0 and .gpu_resources
        zreps = fix_targets([zpath], self.gi, self.snaps, dry_run=False, backup_root=bdir, lang="en")
        self.assertEqual(zreps[0].status, "FIXED")
        zout = Path(zreps[0].output_path)
        self.assertTrue(zout.exists())
        with zipfile.ZipFile(zout, "r") as zf:
            zpatch = PatchArchive.from_bytes(zf.read("Armor/9ba626afa44a3aa3.patch_0"))
            zgpu = zf.read("Armor/9ba626afa44a3aa3.patch_0.gpu_resources")
            self.assertEqual(zpatch.records[0].payload, pa.records[0].payload)
            self.assertEqual(zgpu, new_gpu)

    def test_rotated_origin_updates_normals_and_world_pos(self) -> None:
        from hd2_anim_fixer.stingray import decode_packed_oct_norm, mat4_transform_dir

        mod_nodes = [
            ("StingrayEntityRoot", 0, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("FbxAxisSystem_ConvertNode", 0, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("game_mesh", 1, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
            ("g_helmet", 2, (0.5, -0.2, 1.0), (1.0, 1.0, 1.0)),
        ]
        mod_verts = [((1.0, 0.0, 0.0), (1.0, 0.0, 0.0)), ((0.0, 2.0, 0.0), (0.0, 1.0, 0.0))]
        mod_toc, mod_gpu = _build_full_unit_with_gpu(mod_nodes, [(0xAABBCC01, 3, 0, 2)], [0], [mod_verts])
        u = UnitTocFile.from_bytes(mod_toc)
        # Rotate g_helmet (idx 3) 90 degrees around Z in Stingray matrix
        rot90_st = (
            0.0, 1.0, 0.0, 0.0,
            -1.0, 0.0, 0.0, 0.0,
            0.0, 0.0, 1.0, 0.0,
            0.5, -0.2, 1.0, 1.0,
        )
        u.matrices_v16[3] = rot90_st
        mod_toc_rot = u.to_bytes()
        mod_patch = _pack_patch([(self.armor_unit_id, UNIT_TYPE, mod_toc_rot)])

        van_u = self.gi.get_vanilla_unit(f"{self.armor_unit_id:016x}")
        self.assertIsNotNone(van_u)
        m_old = st_to_mat4(rot90_st)
        m_van = st_to_mat4(van_u.matrices_v16[van_u.mesh_infos[0].transform_index])

        from hd2_anim_fixer.fixer import process_patch_bundle

        rep, out_p, out_g = process_patch_bundle(
            mod_patch, "rot_unit", self.gi, self.snaps, gpu_bytes=mod_gpu, dry_run=False, lang="en"
        )
        self.assertEqual(rep.status, "FIXED")
        self.assertEqual(rep.fixed_origins, 1)
        self.assertIsNotNone(out_g)
        for vi, (vp, vn) in enumerate(mod_verts):
            w_old = mat4_transform_point(m_old, vp)
            wn_old = mat4_transform_dir(m_old, vn)
            new_p = struct.unpack_from("<3f", out_g, vi * 20 + 4)
            new_n = decode_packed_oct_norm(struct.unpack_from("<I", out_g, vi * 20 + 16)[0])
            w_new = mat4_transform_point(m_van, new_p)
            wn_new = mat4_transform_dir(m_van, new_n)
            for c in range(3):
                self.assertAlmostEqual(w_old[c], w_new[c], places=4)
                self.assertAlmostEqual(wn_old[c], wn_new[c], places=2)

    def test_reverse_unit_55_downgrade_and_roundtrip(self) -> None:
        # Register synthetic new (86-bone) & old (85-bone) cha_avatar in GameIndex + snapshots with l_hand override
        old_names = [nm for nm, _, _, _ in self.old_cha_nodes]
        new_names = [nm for nm, _, _, _ in self.new_cha_nodes]
        van_b = BonesData.from_bytes(_build_bones_blob(new_names))
        self.gi.bones[f"{CHA_AVATAR_ID:016x}"] = {
            "hashes": van_b.bone_hashes,
            "names": van_b.bone_names,
            "lods": van_b.lod_counts,
        }
        snaps = BoneSnapshotStore(self.td / "unit_rev_snaps.json")
        snaps.add_bones_record(f"{CHA_AVATAR_ID:016x}", old_names, tag="old_cha")
        lh_h = murmur32_hash("l_hand")
        old_lh_lt = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, -0.65, 0.14, 0.21, 1.0, 1.0, 1.0, 0.0)
        old_lh_mat = (1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, -0.65, 0.14, 1.21, 1.0)
        snaps.data["skeletons"][f"{CHA_AVATAR_ID:016x}"][str(len(old_names))][0]["unit_node_overrides"] = {
            f"{lh_h:08x}": {"lt16": list(old_lh_lt), "mat16": list(old_lh_mat)}
        }

        # New-version armor unit embedding attach_utility_slot (idx 6) and shifted l_hand (idx 7) + BoneInfo binding idx 6 -> should redirect cleanly to spine1 (5)
        new_armor_nodes = list(self.new_cha_nodes) + [("g_helmet", 2, (0.0, 0.0, 0.0), (1.0, 1.0, 1.0))]
        helmet_ti = len(new_armor_nodes) - 1
        util_ti = new_names.index("attach_utility_slot")
        lh_ti = new_names.index("l_hand")
        spine_ti = new_names.index("spine1")
        verts = [((0.0, 0.0, 0.0), (0.0, 0.0, 1.0)), ((0.1, 0.2, 0.3), (0.0, 1.0, 0.0))]
        new_toc, new_gpu = _build_full_unit_with_gpu(
            new_armor_nodes, [(0xAABBCC01, helmet_ti, 0, 2)], [spine_ti, util_ti, lh_ti], [verts]
        )
        mod_patch = _pack_patch([(self.armor_unit_id, UNIT_TYPE, new_toc)])

        rep, rev_p, rev_g = process_patch_bundle(
            mod_patch, "unit_rev", self.gi, snaps, gpu_bytes=new_gpu, dry_run=False, fix_origins=False, reverse=True, lang="en"
        )
        self.assertEqual(rep.status, "FIXED")
        self.assertEqual(rep.fixed_units, 1)
        self.assertIsNone(rev_g)

        u_rev = UnitTocFile.from_bytes(PatchArchive.from_bytes(rev_p).records[0].payload)
        self.assertNotIn(murmur32_hash("attach_utility_slot"), u_rev.name_hashes)
        self.assertEqual(len(u_rev.name_hashes), len(new_armor_nodes) - 1)
        new_lh_ti = u_rev.name_hashes.index(lh_h)
        new_spine_ti = u_rev.name_hashes.index(murmur32_hash("spine1"))
        self.assertAlmostEqual(u_rev.matrices_v16[new_lh_ti][12], -0.65, places=5)
        self.assertAlmostEqual(u_rev.matrices_v16[new_lh_ti][13], 0.14, places=5)
        self.assertAlmostEqual(u_rev.matrices_v16[new_lh_ti][14], 1.21, places=5)
        # util_ti redirected onto spine1; BoneInfo length intact & inverse bind valid
        self.assertEqual(u_rev.bone_infos[0].real_indices, [new_spine_ti, new_spine_ti, new_lh_ti])
        m_mesh = st_to_mat4(u_rev.matrices_v16[u_rev.mesh_infos[0].transform_index])
        expected_bi_lh = mat4_mul(mat4_inv(st_to_mat4(u_rev.matrices_v16[new_lh_ti])), m_mesh)
        self.assertLess(mat4_max_diff(st_to_mat4(u_rev.bone_infos[0].bones_v16[2]), expected_bi_lh), 1e-5)

        # Idempotence on already-downgraded unit
        rep2, _ = process_patch_bytes(rev_p, "unit_rev_ok", self.gi, snaps, dry_run=True, fix_origins=False, reverse=True, lang="en")
        self.assertEqual(rep2.status, "OK")

        # Forward fix restores attach_utility_slot and shifted l_hand cleanly
        rep3, fwd_p = process_patch_bytes(rev_p, "unit_rev_fwd", self.gi, snaps, dry_run=False, fix_origins=False, reverse=False, lang="en")
        self.assertEqual(rep3.status, "FIXED")
        u_fwd = UnitTocFile.from_bytes(PatchArchive.from_bytes(fwd_p).records[0].payload)
        self.assertIn(murmur32_hash("attach_utility_slot"), u_fwd.name_hashes)
        self.assertAlmostEqual(u_fwd.matrices_v16[u_fwd.name_hashes.index(lh_h)][12], -0.66, places=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
