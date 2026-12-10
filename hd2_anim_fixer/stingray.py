"""Pure-Python Stingray / Helldivers 2 binary readers, writers, and bone-remapping codecs."""

from __future__ import annotations

import math
import struct
import sys
from dataclasses import dataclass
import os
from math import ceil
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .i18n import tr

UNIT_TYPE = 0xE0A48D0BE9A7453F
BONES_TYPE = 0x18DEAD01056B72E9
SM_TYPE = 0xA486D4045106165C
ANIM_TYPE = 0x931E336D7646CC26

CHA_AVATAR_ID = 0x4D1C334D294DFA97
CHA_AVATAR_ID_HEX = "4d1c334d294dfa97"

PATCH_MAGIC = 0xF0000011
DSAR_MAGIC = 0x52415344


def _load_lz4_decompress():
    try:
        import lz4.block as blk
        return blk.decompress
    except ImportError:
        pass
    # Fallback to bundled lz4 inside installed Blender HD2SDK addons if present
    appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
    blender_root = appdata / "Blender Foundation/Blender"
    tag = f"lz4_{sys.version_info.major}{sys.version_info.minor}"
    if blender_root.is_dir():
        for cand in sorted(blender_root.glob(f"*/scripts/addons/HD2SDK*/utils/{tag}"), reverse=True):
            utils_dir = cand.parent
            if str(utils_dir) not in sys.path:
                sys.path.insert(0, str(utils_dir))
            try:
                mod = __import__(f"{tag}.block", fromlist=["decompress"])
                return mod.decompress
            except ImportError:
                pass
    raise RuntimeError(tr("err.no_lz4"))


_lz4_decompress = None


def decompress_lz4(data: bytes, uncompressed_size: int) -> bytes:
    global _lz4_decompress
    if _lz4_decompress is None:
        _lz4_decompress = _load_lz4_decompress()
    return _lz4_decompress(data, uncompressed_size=uncompressed_size)


def murmur32_hash(text: str) -> int:
    """HD2SDK-compatible 64-bit murmur>>32 string hash for bone names."""
    # Exact 64-bit MurmurHash64A (seed=0) matching HD2SDK utils/hashing.py
    data = text.encode("utf-8")
    m = 0xC6A4A7935BD1E995
    r = 47
    mask = 0xFFFFFFFFFFFFFFFF
    h = (len(data) * m) & mask
    nblocks = len(data) // 8
    for i in range(nblocks):
        k = struct.unpack_from("<Q", data, i * 8)[0]
        k = (k * m) & mask
        k ^= k >> r
        k = (k * m) & mask
        h ^= k
        h = (h * m) & mask
    tail = data[nblocks * 8 :]
    for shift_idx, byte in enumerate(tail):
        h ^= byte << (8 * shift_idx)
    if tail:
        h = (h * m) & mask
    h ^= h >> r
    h = (h * m) & mask
    h ^= h >> r
    return (h >> 32) & 0xFFFFFFFF


@dataclass
class PatchRecord:
    file_id: int
    type_id: int
    data_offset: int
    stream_offset: int
    gpu_offset: int
    unk1: int
    unk2: int
    size: int
    stream_size: int
    gpu_size: int
    unk3: int
    unk4: int
    entry_index: int
    payload: bytes


class PatchArchive:
    """Reader/writer for Stingray TOC/Patch bundles (magic 0xF0000011)."""

    def __init__(self, header72: bytes, type_table: bytes, records: List[PatchRecord]):
        self.header72 = header72
        self.type_table = type_table
        self.records = records

    @classmethod
    def from_bytes(cls, data: bytes) -> "PatchArchive":
        if len(data) < 72:
            raise ValueError(f"Patch file too small ({len(data)} bytes)")
        magic, ntypes, nfiles, _ = struct.unpack_from("<4I", data, 0)
        if magic != PATCH_MAGIC:
            raise ValueError(f"Unexpected magic {magic:#x} (expected {PATCH_MAGIC:#x})")
        type_end = 72 + 32 * ntypes
        ent_end = type_end + 80 * nfiles
        if len(data) < ent_end:
            raise ValueError(f"Truncated patch TOC ({len(data)} < {ent_end})")
        header72 = data[:72]
        type_table = data[72:type_end]
        records: List[PatchRecord] = []
        for i in range(nfiles):
            o = type_end + 80 * i
            fid, tid, st, soff, goff, u1, u2, sz, ssz, gsz, u3, u4, idx = struct.unpack_from(
                "<QQQQQQQIIIIII", data, o
            )
            payload = data[st : st + sz] if sz > 0 else b""
            records.append(
                PatchRecord(fid, tid, st, soff, goff, u1, u2, sz, ssz, gsz, u3, u4, idx, payload)
            )
        return cls(header72, type_table, records)

    def to_bytes(self) -> bytes:
        nfiles = len(self.records)
        ent_base = 72 + len(self.type_table)
        payload_start = ent_base + 80 * nfiles
        out = bytearray()
        out.extend(self.header72)
        out.extend(self.type_table)
        out.extend(bytearray(80 * nfiles))
        cur = payload_start
        for i, rec in enumerate(self.records):
            sz = len(rec.payload)
            st = cur if sz > 0 else 0
            struct.pack_into(
                "<QQQQQQQIIIIII",
                out,
                ent_base + 80 * i,
                rec.file_id,
                rec.type_id,
                st,
                rec.stream_offset,
                rec.gpu_offset,
                rec.unk1,
                rec.unk2,
                sz,
                rec.stream_size,
                rec.gpu_size,
                rec.unk3,
                rec.unk4,
                rec.entry_index,
            )
            if sz > 0:
                out.extend(rec.payload)
                cur += sz
        return bytes(out)


@dataclass
class BonesData:
    bone_hashes: List[int]
    bone_names: List[str]
    lod_counts: List[int]
    unk_array: List[float]

    @property
    def num_bones(self) -> int:
        return len(self.bone_names)

    @classmethod
    def from_bytes(cls, data: bytes) -> "BonesData":
        num_names, num_lods = struct.unpack_from("<II", data, 0)
        off = 8
        unk_array = list(struct.unpack_from(f"<{num_lods}f", data, off))
        off += 4 * num_lods
        bone_hashes = list(struct.unpack_from(f"<{num_names}I", data, off))
        off += 4 * num_names
        lod_counts = list(struct.unpack_from(f"<{num_lods}I", data, off))
        off += 4 * num_lods
        raw_names = data[off:].split(b"\x00")
        if raw_names and raw_names[-1] == b"":
            raw_names.pop()
        bone_names = [n.decode("utf-8", "replace") for n in raw_names]
        if len(bone_names) != num_names or len(bone_hashes) != num_names:
            raise ValueError(
                f".bones layout mismatch: num_names={num_names}, decoded={len(bone_names)}, hashes={len(bone_hashes)}"
            )
        return cls(bone_hashes, bone_names, lod_counts, unk_array)


def _mat3_to_quat_xyzw(m16: Sequence[float]) -> List[float]:
    # TransformInfo stores 3x3 basis columns transposed relative to quaternion convention
    Mt = [
        [m16[0], m16[3], m16[6]],
        [m16[1], m16[4], m16[7]],
        [m16[2], m16[5], m16[8]],
    ]
    tr = Mt[0][0] + Mt[1][1] + Mt[2][2]
    if tr > 0:
        S = math.sqrt(tr + 1.0) * 2.0
        qw = 0.25 * S
        qx = (Mt[2][1] - Mt[1][2]) / S
        qy = (Mt[0][2] - Mt[2][0]) / S
        qz = (Mt[1][0] - Mt[0][1]) / S
    elif Mt[0][0] > Mt[1][1] and Mt[0][0] > Mt[2][2]:
        S = math.sqrt(1.0 + Mt[0][0] - Mt[1][1] - Mt[2][2]) * 2.0
        qw = (Mt[2][1] - Mt[1][2]) / S
        qx = 0.25 * S
        qy = (Mt[0][1] + Mt[1][0]) / S
        qz = (Mt[0][2] + Mt[2][0]) / S
    elif Mt[1][1] > Mt[2][2]:
        S = math.sqrt(1.0 + Mt[1][1] - Mt[0][0] - Mt[2][2]) * 2.0
        qw = (Mt[0][2] - Mt[2][0]) / S
        qx = (Mt[0][1] + Mt[1][0]) / S
        qy = 0.25 * S
        qz = (Mt[1][2] + Mt[2][1]) / S
    else:
        S = math.sqrt(1.0 + Mt[2][2] - Mt[0][0] - Mt[1][1]) * 2.0
        qw = (Mt[1][0] - Mt[0][1]) / S
        qx = (Mt[0][2] + Mt[2][0]) / S
        qy = (Mt[1][2] + Mt[2][1]) / S
        qz = 0.25 * S
    return [float(qx), float(qy), float(qz), float(qw)]


class UnitHeaderInfo:
    """Fast extraction of .bones ref, .state_machine ref, and local rest poses from .unit."""

    def __init__(self, bones_ref: int, sm_ref: int, rest_by_hash: Dict[int, Tuple[List[float], List[float], List[float]]]):
        self.bones_ref = bones_ref
        self.sm_ref = sm_ref
        self.rest_by_hash = rest_by_hash

    @classmethod
    def from_bytes(cls, data: bytes, with_transforms: bool = True) -> "UnitHeaderInfo":
        if len(data) < 0x38:
            raise ValueError(f"Unit blob too small ({len(data)})")
        bones_ref = struct.unpack_from("<Q", data, 0x08)[0]
        sm_ref = struct.unpack_from("<Q", data, 0x20)[0]
        rest_by_hash: Dict[int, Tuple[List[float], List[float], List[float]]] = {}
        if with_transforms:
            tr_off = struct.unpack_from("<I", data, 0x34)[0]
            if tr_off >= 0x38 and tr_off + 16 <= len(data):
                ntr = struct.unpack_from("<I", data, tr_off)[0]
                hash_off = tr_off + 16 + 132 * ntr
                if ntr > 0 and hash_off + 4 * ntr <= len(data):
                    hashes = struct.unpack_from(f"<{ntr}I", data, hash_off)
                    for i, bh in enumerate(hashes):
                        if bh in rest_by_hash:
                            continue
                        m = struct.unpack_from("<16f", data, tr_off + 16 + 64 * i)
                        pos = [float(m[9]), float(m[10]), float(m[11])]
                        rot = _mat3_to_quat_xyzw(m)
                        scale = [float(m[12]), float(m[13]), float(m[14])]
                        rest_by_hash[bh] = (pos, rot, scale)
        return cls(bones_ref, sm_ref, rest_by_hash)


def extract_sm_animation_ids(blob: bytes) -> List[int]:
    """Quickly extract unique animation IDs referenced by any .state_machine blob."""
    if len(blob) < 12:
        return []
    layer_table = struct.unpack_from("<I", blob, 8)[0]
    if not layer_table or layer_table + 4 > len(blob):
        return []
    nlayers = struct.unpack_from("<I", blob, layer_table)[0]
    out: List[int] = []
    seen = set()
    for li in range(nlayers):
        lrel = struct.unpack_from("<I", blob, layer_table + 4 + 4 * li)[0]
        layer = layer_table + lrel
        if layer + 12 > len(blob):
            continue
        nstates = struct.unpack_from("<I", blob, layer + 8)[0]
        for si in range(nstates):
            srel = struct.unpack_from("<I", blob, layer + 12 + 4 * si)[0]
            state = layer + srel
            if state + 20 > len(blob):
                continue
            acnt, aoff = struct.unpack_from("<II", blob, state + 12)
            base = state + aoff
            if acnt > 0 and base + 8 * acnt <= len(blob):
                for aid in struct.unpack_from(f"<{acnt}Q", blob, base):
                    if aid not in seen:
                        seen.add(aid)
                        out.append(aid)
    return out


class StateMachineAsset:
    """Parser and bone-remapper for .state_machine BlendMasks and Ragdolls."""

    def __init__(self, raw: bytes):
        if len(raw) < 0x50:
            raise ValueError("StateMachine too small")
        self.raw = raw
        hdr = list(struct.unpack_from("<20I", raw, 0))
        self.header = hdr
        self.blend_mask_count = hdr[7]
        self.blend_mask_offset = hdr[8]
        self.unk00_size, self.unk00_offset = hdr[9], hdr[10]
        self.unk01_size, self.unk01_offset = hdr[11], hdr[12]
        self.unk02_size, self.unk02_offset = hdr[13], hdr[14]
        self.unk03_size, self.unk03_offset = hdr[15], hdr[16]
        self.ragdoll_count, self.ragdoll_offset = hdr[17], hdr[18]

        # Determine end of static pre_blend_mask section
        candidates = [
            off
            for off in (
                self.blend_mask_offset,
                self.unk00_offset if self.unk00_size else 0,
                self.unk01_offset if self.unk01_size else 0,
                self.unk02_offset if self.unk02_size else 0,
                self.unk03_offset if self.unk03_size else 0,
                self.ragdoll_offset if self.ragdoll_count else 0,
            )
            if off > 0
        ]
        self.prefix_end = min(candidates) if candidates else len(raw)
        self.prefix_bytes = raw[0x50 : self.prefix_end]
        self.animation_ids = extract_sm_animation_ids(raw)

        self.blend_masks: List[List[float]] = []
        if self.blend_mask_count > 0 and self.blend_mask_offset > 0:
            bm_base = self.blend_mask_offset
            cnt = struct.unpack_from("<I", raw, bm_base)[0]
            rels = struct.unpack_from(f"<{cnt}I", raw, bm_base + 4)
            for rel in rels:
                off = bm_base + rel
                bcnt = struct.unpack_from("<I", raw, off)[0]
                weights = list(struct.unpack_from(f"<{bcnt}f", raw, off + 4))
                self.blend_masks.append(weights)

        def _slice_next(start_off: int) -> bytes:
            if not start_off:
                return b""
            later = [
                o
                for o in (
                    self.unk00_offset if self.unk00_size else 0,
                    self.unk01_offset if self.unk01_size else 0,
                    self.unk02_offset if self.unk02_size else 0,
                    self.unk03_offset if self.unk03_size else 0,
                    self.ragdoll_offset if self.ragdoll_count else 0,
                    len(raw),
                )
                if o > start_off
            ]
            end_off = min(later) if later else len(raw)
            return raw[start_off:end_off]

        self.unk00_blob = _slice_next(self.unk00_offset) if self.unk00_size else b""
        self.unk01_blob = _slice_next(self.unk01_offset) if self.unk01_size else b""
        self.unk02_blob = _slice_next(self.unk02_offset) if self.unk02_size else b""
        self.unk03_blob = _slice_next(self.unk03_offset) if self.unk03_size else b""

        self.ragdolls: List[Tuple[int, bytes]] = []
        if self.ragdoll_count > 0 and self.ragdoll_offset > 0:
            for ri in range(self.ragdoll_count):
                ro = self.ragdoll_offset + 56 * ri
                bidx = struct.unpack_from("<I", raw, ro)[0]
                self.ragdolls.append((bidx, raw[ro + 4 : ro + 56]))

    @staticmethod
    def _parse_unk02_ik_entries(blob: bytes) -> List[Tuple[int, int, int, int, List[int]]]:
        """Parse unk02 HKIK entries as (chunk_start, ik_type, name_hash, [slot_abs_offsets], [bone_indices])."""
        if len(blob) < 4:
            return []
        cnt = struct.unpack_from("<I", blob, 0)[0]
        if cnt == 0 or 4 + 4 * cnt > len(blob):
            return []
        offs = struct.unpack_from(f"<{cnt}I", blob, 4)
        out: List[Tuple[int, int, int, int, List[int]]] = []
        prev = 4 + 4 * cnt
        for i, st in enumerate(offs):
            en = offs[i + 1] if i + 1 < cnt else len(blob)
            if st < prev or st > en or en > len(blob):
                return []
            prev = en
            chunk = blob[st:en]
            if len(chunk) < 0x18:
                continue
            ik_type, ver, name_hash, tag = struct.unpack_from("<4I", chunk, 0)
            if ver != 2 or tag != 5:
                continue
            if ik_type == 0:
                rel_slots = (0x12, 0x14, 0x16)
            elif ik_type == 1:
                rel_slots = (0x10, 0x12, 0x14, 0x16)
            else:
                continue
            abs_offs = [st + r for r in rel_slots]
            bones = [struct.unpack_from("<h", blob, ao)[0] for ao in abs_offs]
            out.append((st, ik_type, name_hash, abs_offs, bones))
        return out

    def _comparable_ik_pairs(
        self,
        vanilla_sm: Optional["StateMachineAsset"],
    ) -> List[Tuple[List[int], List[int]]]:
        """Return matching (mod_ik_bones, van_ik_bones) pairs keyed by (ik_type, name_hash)."""
        if vanilla_sm is None or not self.unk02_blob or not vanilla_sm.unk02_blob:
            return []
        mod_entries = self._parse_unk02_ik_entries(self.unk02_blob)
        van_entries = self._parse_unk02_ik_entries(vanilla_sm.unk02_blob)
        if not mod_entries or not van_entries:
            return []
        van_by_key: Dict[Tuple[int, int], List[int]] = {
            (ik_t, nh): bones for _, ik_t, nh, _, bones in van_entries
        }
        return [
            (bones, van_by_key[(ik_t, nh)])
            for _, ik_t, nh, _, bones in mod_entries
            if (ik_t, nh) in van_by_key
        ]

    def needs_ik_repair(
        self,
        vanilla_sm: Optional["StateMachineAsset"],
        candidates: Sequence[Tuple[int, List[Optional[int]]]],
    ) -> Optional[Tuple[int, List[Optional[int]]]]:
        """Detect stale pre-update bone indices in unk02 HKIK chains when BlendMasks were already updated."""
        comparable = self._comparable_ik_pairs(vanilla_sm)
        if not comparable:
            return None
        direct_matches = sum(1 for mb, vb in comparable if mb == vb)
        if direct_matches == len(comparable):
            return None

        best_score = direct_matches
        best_cand: Optional[Tuple[int, List[Optional[int]]]] = None
        for old_cnt, mapping in candidates:
            mapped_matches = 0
            valid = True
            for mb, vb in comparable:
                remapped: List[int] = []
                for b in mb:
                    if b < 0:
                        remapped.append(b)
                    elif 0 <= b < len(mapping):
                        nb = mapping[b]
                        if nb is None:
                            valid = False
                            break
                        remapped.append(nb)
                    else:
                        valid = False
                        break
                if not valid:
                    break
                if remapped == vb:
                    mapped_matches += 1
            if valid and mapped_matches > best_score:
                best_score = mapped_matches
                best_cand = (old_cnt, mapping)
        return best_cand

    def needs_reverse_ik_repair(
        self,
        vanilla_sm: Optional["StateMachineAsset"],
        new_to_old: Sequence[Optional[int]],
    ) -> bool:
        """Detect un-downgraded vanilla bone indices in unk02 HKIK chains when BlendMasks already match legacy."""
        comparable = self._comparable_ik_pairs(vanilla_sm)
        if not comparable:
            return False
        n = len(new_to_old)
        van_matches = 0
        target_matches = 0
        remapped_valid = 0
        for mb, vb in comparable:
            target: List[int] = []
            ok = True
            for b in vb:
                if b < 0:
                    target.append(b)
                elif 0 <= b < n and new_to_old[b] is not None:
                    target.append(new_to_old[b])  # type: ignore[arg-type]
                else:
                    ok = False
                    break
            if not ok:
                continue
            remapped_valid += 1
            if mb == vb:
                van_matches += 1
            if mb == target:
                target_matches += 1
        return remapped_valid > 0 and van_matches > target_matches

    def remap_bones(
        self,
        old_to_new: Sequence[Optional[int]],
        new_bone_count: int,
        vanilla_sm: Optional["StateMachineAsset"] = None,
        *,
        remap_blend_masks: bool = True,
        remap_ragdolls: bool = True,
        remap_ik: bool = True,
    ) -> int:
        """Remap matching BlendMasks, Ragdolls, and HKIK (unk02) chains. Returns change count."""
        changes = 0
        old_n = len(old_to_new)
        new_to_old: Dict[int, int] = {}
        for oi, ni in enumerate(old_to_new):
            if ni is not None:
                new_to_old[ni] = oi

        if remap_blend_masks:
            for mi, weights in enumerate(self.blend_masks):
                if len(weights) != old_n:
                    continue
                remapped = []
                van_w = (
                    vanilla_sm.blend_masks[mi]
                    if (vanilla_sm is not None and mi < len(vanilla_sm.blend_masks) and len(vanilla_sm.blend_masks[mi]) == new_bone_count)
                    else None
                )
                for ni in range(new_bone_count):
                    if ni in new_to_old:
                        remapped.append(weights[new_to_old[ni]])
                    elif van_w is not None:
                        remapped.append(van_w[ni])
                    else:
                        remapped.append(0.0)
                self.blend_masks[mi] = remapped
                changes += 1

        if remap_ragdolls:
            new_ragdolls: List[Tuple[int, bytes]] = []
            for bidx, rest in self.ragdolls:
                if 0 <= bidx < old_n:
                    nb = old_to_new[bidx]
                    if nb is not None:
                        if nb != bidx:
                            changes += 1
                        new_ragdolls.append((nb, rest))
                    else:
                        changes += 1
                else:
                    new_ragdolls.append((bidx, rest))
            self.ragdolls = new_ragdolls

        if remap_ik and self.unk02_blob:
            ik_entries = self._parse_unk02_ik_entries(self.unk02_blob)
            if ik_entries:
                buf = bytearray(self.unk02_blob)
                ik_changed = False
                for _, _, _, abs_offs, bones in ik_entries:
                    for ao, bidx in zip(abs_offs, bones):
                        if 0 <= bidx < old_n:
                            nb = old_to_new[bidx]
                            if nb is not None and nb != bidx:
                                struct.pack_into("<h", buf, ao, nb)
                                ik_changed = True
                                changes += 1
                if ik_changed:
                    self.unk02_blob = bytes(buf)

        return changes

    def to_bytes(self) -> bytes:
        hdr = list(self.header)
        buf = bytearray(80)
        buf.extend(self.prefix_bytes)

        if self.blend_mask_count > 0:
            bm_start = len(buf)
            hdr[7] = len(self.blend_masks)
            hdr[8] = bm_start
            buf.extend(struct.pack("<I", len(self.blend_masks)))
            rel_pos = len(buf)
            buf.extend(bytearray(4 * len(self.blend_masks)))
            for idx, weights in enumerate(self.blend_masks):
                struct.pack_into("<I", buf, rel_pos + 4 * idx, len(buf) - bm_start)
                buf.extend(struct.pack(f"<I{len(weights)}f", len(weights), *weights))
            # Preserve tail padding after last blend mask if unk00/unk01/rag starts later
            while len(buf) % 4 != 0:
                buf.append(0)
        else:
            hdr[7] = 0
            hdr[8] = 0

        def _append_section(orig_off: int, size_val: int, blob: bytes, idx_sz: int, idx_off: int):
            if size_val > 0 and blob:
                if orig_off:
                    while (len(buf) % 8) != (orig_off % 8):
                        buf.append(0)
                hdr[idx_sz] = size_val
                hdr[idx_off] = len(buf)
                buf.extend(blob)
            else:
                hdr[idx_sz] = 0
                hdr[idx_off] = 0

        _append_section(self.unk00_offset, self.unk00_size, self.unk00_blob, 9, 10)
        _append_section(self.unk01_offset, self.unk01_size, self.unk01_blob, 11, 12)
        _append_section(self.unk02_offset, self.unk02_size, self.unk02_blob, 13, 14)
        _append_section(self.unk03_offset, self.unk03_size, self.unk03_blob, 15, 16)

        if self.ragdolls:
            if self.ragdoll_offset:
                while (len(buf) % 8) != (self.ragdoll_offset % 8):
                    buf.append(0)
            hdr[17] = len(self.ragdolls)
            hdr[18] = len(buf)
            for bidx, rest in self.ragdolls:
                buf.extend(struct.pack("<I", bidx))
                buf.extend(rest)
        else:
            hdr[17] = 0
            hdr[18] = 0

        struct.pack_into("<20I", buf, 0, *hdr)
        return bytes(buf)


def _decompress_pos(vals: Tuple[int, int, int]) -> List[float]:
    return [(v - 32767.0) * (10.0 / 32767.0) for v in vals]


def _decompress_rot(val: int) -> List[float]:
    first = (((val & 0xFFC) >> 2) - 512.0) / 512.0 * 0.75
    second = (((val & 0x3FF000) >> 12) - 512.0) / 512.0 * 0.75
    third = (((val & 0xFFC00000) >> 22) - 512.0) / 512.0 * 0.75
    largest_idx = val & 0x3
    sq = max(0.0, 1.0 - third * third - second * second - first * first)
    largest_val = math.sqrt(sq)
    if largest_idx == 0:
        return [largest_val, first, second, third]
    if largest_idx == 1:
        return [third, largest_val, first, second]
    if largest_idx == 2:
        return [second, third, largest_val, first]
    return [first, second, third, largest_val]


@dataclass
class RawBoneInitialState:
    c_pos: int
    c_rot: int
    c_scale: int
    raw_bytes: bytes

    def decode_pose(self) -> Tuple[List[float], List[float], List[float]]:
        o = 0
        if self.c_pos:
            pos = _decompress_pos(struct.unpack_from("<3H", self.raw_bytes, o))
            o += 6
        else:
            pos = list(struct.unpack_from("<3f", self.raw_bytes, o))
            o += 12
        if self.c_rot:
            rot = _decompress_rot(struct.unpack_from("<I", self.raw_bytes, o)[0])
            o += 4
        else:
            rot = list(struct.unpack_from("<4f", self.raw_bytes, o))
            o += 16
        if self.c_scale:
            scale = _decompress_pos(struct.unpack_from("<3H", self.raw_bytes, o))
        else:
            scale = list(struct.unpack_from("<3f", self.raw_bytes, o))
        return pos, rot, scale

    @classmethod
    def from_uncompressed(cls, pos: Sequence[float], rot: Sequence[float], scale: Sequence[float]) -> "RawBoneInitialState":
        raw = struct.pack("<3f4f3f", pos[0], pos[1], pos[2], rot[0], rot[1], rot[2], rot[3], scale[0], scale[1], scale[2])
        return cls(0, 0, 0, raw)


class AnimationAsset:
    """Lossless raw-preserving Stingray .animation reader, remapper, and serializer."""

    def __init__(
        self,
        unk: int,
        bone_count: int,
        anim_length: float,
        file_size: int,
        hashes1: bytes,
        hashes2: bytes,
        unk2: int,
        initial_states: List[RawBoneInitialState],
        hashes_floats: bytes,
        entries: List[Tuple[int, Optional[int], Optional[int], bytearray]],
        is_additive: bool,
    ):
        self.unk = unk
        self.bone_count = bone_count
        self.anim_length = anim_length
        self.file_size = file_size
        self.hashes1 = hashes1
        self.hashes2 = hashes2
        self.unk2 = unk2
        self.initial_states = initial_states
        self.hashes_floats = hashes_floats
        self.entries = entries  # list of (typ, sub, bone_or_None, mutable_raw_bytes)
        self.is_additive = is_additive

    @classmethod
    def from_bytes(cls, data: bytes) -> "AnimationAsset":
        unk, bone_count, anim_length, file_size, h1, h2 = struct.unpack_from("<IIfIII", data, 0)
        pos = 24
        hashes1 = data[pos : pos + 8 * h1]
        pos += 8 * h1
        hashes2 = data[pos : pos + 8 * h2]
        pos += 8 * h2
        unk2 = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        nbytes = ceil(3 * bone_count / 8)
        if nbytes % 2 == 1:
            nbytes += 1
        bit_bytes = data[pos : pos + nbytes]
        pos += nbytes
        bits: List[int] = []
        for byte in bit_bytes:
            for bit_i in range(8):
                bits.append((byte >> bit_i) & 1)

        initial_states: List[RawBoneInitialState] = []
        is_additive = False
        for x in range(bone_count):
            cp, cr, cs = bits[3 * x], bits[3 * x + 1], bits[3 * x + 2]
            sz = (6 if cp else 12) + (4 if cr else 16) + (6 if cs else 12)
            raw_b = data[pos : pos + sz]
            pos += sz
            st = RawBoneInitialState(cp, cr, cs, raw_b)
            _, _, sc = st.decode_pose()
            if abs(sc[0]) < 1e-5:
                is_additive = True
            initial_states.append(st)

        hashes_floats = data[pos : pos + 4 * h1]
        pos += 4 * h1

        entries: List[Tuple[int, Optional[int], Optional[int], bytearray]] = []
        while True:
            sub = struct.unpack_from("<H", data, pos)[0]
            if sub == 3:
                pos += 2
                break
            d0, d1 = data[pos], data[pos + 1]
            typ = (d1 & 0xC0) >> 6
            if typ == 0:
                if sub in (4, 6):
                    bone = struct.unpack_from("<I", data, pos + 2)[0]
                    entries.append((typ, sub, bone, bytearray(data[pos : pos + 22])))
                    pos += 22
                elif sub == 5:
                    bone = struct.unpack_from("<I", data, pos + 2)[0]
                    entries.append((typ, sub, bone, bytearray(data[pos : pos + 26])))
                    pos += 26
                elif sub == 2:
                    entries.append((typ, sub, None, bytearray(data[pos : pos + 10])))
                    pos += 10
                else:
                    raise ValueError(f"Unsupported animation entry type=0 subtype={sub} at {pos}")
            else:
                bone = ((d0 & 0xF0) >> 4) | ((d1 & 0x3F) << 4)
                esz = 4 + (4 if typ == 3 else 6)
                entries.append((typ, None, bone, bytearray(data[pos : pos + esz])))
                pos += esz

        return cls(
            unk, bone_count, anim_length, file_size, hashes1, hashes2, unk2,
            initial_states, hashes_floats, entries, is_additive
        )

    def remap_bones(
        self,
        old_to_new: Sequence[Optional[int]],
        new_bone_count: int,
        new_bone_pose_fn: Callable[[int, bool], RawBoneInitialState],
        complete_frames: bool = True,
    ) -> None:
        """Remap initial states and keyframe bone indices in-place.

        Some mods (typically weapon / TPV animation packs) key **every** bone of every frame,
        i.e. ``len(entries) == old_bone_count * frames`` with ascending bone indices per frame.
        For those streams the remap must also append one keyframe per frame for every newly
        inserted bone, otherwise the stream keeps ``old_bone_count`` entries per frame while the
        header now claims ``new_bone_count``; the engine then mis-walks the frame data and the
        game crashes on the affected animation.  ``complete_frames`` keeps that invariant.
        """
        new_to_old: Dict[int, int] = {}
        for oi, ni in enumerate(old_to_new):
            if ni is not None:
                new_to_old[ni] = oi
        old_count = len(old_to_new)

        # Detect a dense ("every bone keyed in every frame") stream.
        dense = False
        steps = 0
        if old_count > 0 and self.entries and len(self.entries) % old_count == 0:
            steps = len(self.entries) // old_count
            dense = steps > 0
            for s in range(steps):
                block = self.entries[s * old_count:(s + 1) * old_count]
                bones = [b for _, _, b, _ in block]
                if any(b is None for b in bones):
                    dense = False
                    break
                if bones != sorted(bones) or sorted(set(bones)) != list(range(old_count)):
                    dense = False
                    break

        # Detect the "paired keying" layout also used by several weapon / TPV packs:
        # each frame holds a fixed bone order where every bone contributes exactly two
        # entries (typ=0/sub=4 rotation, typ=0/sub=5 rotation+translation).  The frame count
        # then is old_bone_count * 2 and the engine relies on that fixed stride.
        pair_frames = 0
        pair_dense = False
        frame_size = 2 * old_count
        if old_count > 0 and self.entries and frame_size > 0 and len(self.entries) % frame_size == 0:
            pair_frames = len(self.entries) // frame_size
            pair_dense = pair_frames > 0
            for f in range(min(pair_frames, 4)):
                block = self.entries[f * frame_size:(f + 1) * frame_size]
                bones = [b for _, _, b, _ in block]
                if any(b is None for b in bones):
                    pair_dense = False
                    break
                if len(set(bones)) != old_count or sorted(set(bones)) != list(range(old_count)):
                    pair_dense = False
                    break
                if any(bones[i] != bones[i + 1] for i in range(0, len(bones) - 1, 2)):
                    pair_dense = False
                    break

        new_states: List[RawBoneInitialState] = []
        for ni in range(new_bone_count):
            if ni in new_to_old:
                new_states.append(self.initial_states[new_to_old[ni]])
            else:
                new_states.append(new_bone_pose_fn(ni, self.is_additive))
        self.initial_states = new_states
        self.bone_count = new_bone_count

        def _retag(typ: int, sub: Optional[int], raw: bytes, bone_idx: int):
            buf = bytearray(raw)
            if typ == 0:
                struct.pack_into("<I", buf, 2, bone_idx)
            else:
                buf[0] = (buf[0] & 0x0F) | ((bone_idx & 0x0F) << 4)
                buf[1] = (buf[1] & 0xC0) | ((bone_idx >> 4) & 0x3F)
            return (typ, sub, bone_idx, buf)

        inserted = [ni for ni in range(new_bone_count) if ni not in new_to_old]
        if pair_dense and inserted and complete_frames:
            filled: List[Tuple[int, Optional[int], Optional[int], bytearray]] = []
            for f in range(pair_frames):
                block = self.entries[f * frame_size:(f + 1) * frame_size]
                by_old = {block[i][2]: (block[i], block[i + 1]) for i in range(0, frame_size, 2)}
                for i in range(0, frame_size, 2):
                    nb = old_to_new[block[i][2]]
                    if nb is None:
                        continue
                    filled.append(_retag(block[i][0], block[i][1], block[i][3], nb))
                    filled.append(_retag(block[i + 1][0], block[i + 1][1], block[i + 1][3], nb))
                for ni in inserted:
                    src_ni = None
                    if (ni - 1) in new_to_old:
                        src_ni = ni - 1
                    elif (ni + 1) in new_to_old:
                        src_ni = ni + 1
                    if src_ni is None:
                        src_ni = min(new_to_old)
                    src_pair = by_old[new_to_old[src_ni]]
                    filled.append(_retag(src_pair[0][0], src_pair[0][1], src_pair[0][3], ni))
                    filled.append(_retag(src_pair[1][0], src_pair[1][1], src_pair[1][3], ni))
            self.entries = filled
            self.sort_entries_time_major()
            return

        if dense and inserted and complete_frames:
            filled: List[Tuple[int, Optional[int], Optional[int], bytearray]] = []
            for s in range(steps):
                block = self.entries[s * old_count:(s + 1) * old_count]
                by_old = {b: (typ, sub, raw) for typ, sub, b, raw in block}
                for ni in range(new_bone_count):
                    oi = new_to_old.get(ni)
                    if oi is not None:
                        typ, sub, raw = by_old[oi]
                        filled.append(_retag(typ, sub, raw, ni))
                        continue
                    # Inserted bone: reuse the nearest sibling's keyframe as a static pose so the
                    # per-frame entry count stays equal to bone_count.
                    src_ni = None
                    if (ni - 1) in new_to_old:
                        src_ni = ni - 1
                    elif (ni + 1) in new_to_old:
                        src_ni = ni + 1
                    if src_ni is None:
                        src_ni = min(new_to_old)
                    typ, sub, raw = by_old[new_to_old[src_ni]]
                    filled.append(_retag(typ, sub, raw, ni))
            self.entries = filled
            self.sort_entries_time_major()
            return

        new_entries: List[Tuple[int, Optional[int], Optional[int], bytearray]] = []
        for typ, sub, bone, raw in self.entries:
            if bone is None:  # type=0, subtype=2 sound event
                new_entries.append((typ, sub, None, raw))
                continue
            if not (0 <= bone < old_count):
                raise ValueError(f"Animation keyframe bone index {bone} out of old range [0, {old_count})")
            nb = old_to_new[bone]
            if nb is None:
                # Bone was removed in new skeleton: drop keyframe
                continue
            new_entries.append(_retag(typ, sub, raw, nb))
        self.entries = new_entries
        self.sort_entries_time_major()


    @staticmethod
    def _entry_time_ms(typ: int, raw: bytes) -> float:
        """Decode the entry timestamp in milliseconds (extended entries use a float in seconds)."""
        if typ == 0:
            return struct.unpack_from("<f", raw, 6)[0] * 1000.0
        d0, d1, d2, d3 = raw[0], raw[1], raw[2], raw[3]
        return float(((d0 & 0x0F) << 16) | (d3 << 8) | d2)

    def sort_entries_time_major(self) -> None:
        """Rewrite the keyframe stream in the engine's canonical order: time first, then bone index.

        The engine-authored 91-bone assets are stored time-major (all bones of a frame together,
        ascending bone index); a stream left in third-party exporter order (bone-major) plays back
        fine only while the animation bone count differs from the skeleton, but crashes once the
        counts match.  Sorting into (time, bone) order reproduces the engine layout.
        """
        def key(e):
            typ, _sub, _bone, raw = e
            return (self._entry_time_ms(typ, raw), e[2])

        # Sound-event entries (bone is None) carry no bone/time of their own; keep them at their
        # original stream positions and only reorder the bone keyframes.
        positions = [i for i, e in enumerate(self.entries) if e[2] is not None]
        ordered = sorted((self.entries[i] for i in positions), key=key)
        for pos, entry in zip(positions, ordered):
            self.entries[pos] = entry

    def _serialize_half(self, fsize_val: int) -> bytes:
        h1 = len(self.hashes1) // 8
        h2 = len(self.hashes2) // 8
        out = bytearray()
        out.extend(struct.pack("<IIfIII", self.unk, self.bone_count, self.anim_length, fsize_val, h1, h2))
        out.extend(self.hashes1)
        out.extend(self.hashes2)
        out.extend(struct.pack("<H", self.unk2))

        bits: List[int] = []
        for st in self.initial_states:
            bits.extend((st.c_pos, st.c_rot, st.c_scale))
        while len(bits) % 8 != 0:
            bits.append(0)
        bit_bytes = bytearray()
        for idx in range(0, len(bits), 8):
            val = 0
            for b in range(8):
                if bits[idx + b]:
                    val |= 1 << b
            bit_bytes.append(val)
        if len(bit_bytes) % 2 == 1:
            bit_bytes.append(0)
        out.extend(bit_bytes)

        for st in self.initial_states:
            out.extend(st.raw_bytes)
        out.extend(self.hashes_floats)
        for _, _, _, raw in self.entries:
            out.extend(raw)
        out.extend(struct.pack("<H", 0x03))
        end_size = len(out)
        out.extend(struct.pack("<I", end_size))
        return bytes(out)

    def to_bytes(self) -> bytes:
        probe = self._serialize_half(0)
        total_size = len(probe) * 2
        self.file_size = total_size
        first_half = self._serialize_half(total_size)
        return first_half + probe


class SlimArchiveReader:
    """Fast pure-Python reader for Helldivers 2 vanilla bundles (.nxa + loose DSAR/legacy)."""

    def __init__(self, game_data_dir: Path):
        self.data_dir = Path(game_data_dir)
        self.pkg_items: Dict[str, Tuple[int, List[Tuple[int, int, int]]]] = {}
        self.bundle_files: Dict[int, Tuple[object, Dict[int, int], List[Tuple[int, int, int, int, int, int]]]] = {}
        self.loose_dsar: Dict[str, Tuple[Path, Dict[int, int], List[Tuple[int, int, int, int, int, int]]]] = {}
        self.db_packages: List[str] = []
        self._load_metadata()

    def close(self) -> None:
        for fh, _, _ in self.bundle_files.values():
            try:
                fh.close()
            except Exception:
                pass
        self.bundle_files.clear()

    def __enter__(self) -> "SlimArchiveReader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @staticmethod
    def _read_dsar_table(path: Path) -> Optional[Tuple[Dict[int, int], List[Tuple[int, int, int, int, int, int]]]]:
        with open(path, "rb") as f:
            hdr = f.read(32)
            if len(hdr) < 32:
                return None
            magic, _, nchunks = struct.unpack_from("<III", hdr, 0)
            if magic != DSAR_MAGIC:
                return None
            tbl = f.read(32 * nchunks)
            recs = [struct.unpack_from("<QQIIBB6x", tbl, 32 * j) for j in range(nchunks)]
            mp = {r[0]: j for j, r in enumerate(recs)}
            return mp, recs

    def _decompress_dsar_stream(self, fh, mp: Dict[int, int], recs, start_off: int) -> bytes:
        j = mp[start_off]
        out = bytearray()
        n = len(recs)
        while j < n:
            _, coff, usz, csz, ctype, cflag = recs[j]
            if (cflag & 0x02) and len(out) > 0:
                break
            fh.seek(coff)
            chunk = fh.read(csz)
            if ctype == 3:
                chunk = decompress_lz4(chunk, usz)
            out.extend(chunk)
            j += 1
        return bytes(out)

    def _load_metadata(self) -> None:
        db_path = self.data_dir / "bundle_database.data"
        if db_path.exists():
            bd = db_path.read_bytes()
            npkg = struct.unpack_from("<I", bd, 4)[0]
            self.db_packages = [
                bd[0x10 + 0x33 * i : 0x10 + 0x33 * (i + 1)]
                .split(b"\x17")[0]
                .split(b"\x00")[0]
                .decode("ascii", "ignore")
                for i in range(npkg)
            ]

        bnxa_path = self.data_dir / "bundles.nxa"
        if bnxa_path.exists():
            res = self._read_dsar_table(bnxa_path)
            if res:
                mp, recs = res
                with open(bnxa_path, "rb") as f:
                    raw = bytearray()
                    for _, coff, usz, csz, ctype, _ in recs:
                        f.seek(coff)
                        ch = f.read(csz)
                        if ctype == 3:
                            ch = decompress_lz4(ch, usz)
                        raw.extend(ch)
                bnxa = bytes(raw)
                _, num_packages = struct.unpack_from("<II", bnxa, 0x0C)
                for n in range(num_packages):
                    off = 0x18 + n * 0x18
                    bsize, name_off, icnt, ioff = struct.unpack_from("<QIII", bnxa, off)
                    name = bnxa[name_off : bnxa.find(b"\x00", name_off)].decode("ascii", "ignore")
                    if "." in name:
                        continue
                    items = [
                        (
                            struct.unpack_from("<Q", bnxa, ioff + 16 * i)[0],
                            struct.unpack_from("<I", bnxa, ioff + 16 * i + 8)[0],
                            bnxa[ioff + 16 * i + 0x0F],
                        )
                        for i in range(icnt)
                    ]
                    self.pkg_items[name] = (bsize, items)

        for bf in sorted(self.data_dir.glob("bundles.*.nxa")):
            parts = bf.name.split(".")
            if len(parts) == 3 and parts[1].isdigit():
                bidx = int(parts[1])
                res = self._read_dsar_table(bf)
                if res:
                    self.bundle_files[bidx] = (open(bf, "rb"), res[0], res[1])

    def _get_bundle_res(self, bidx: int, start_off: int) -> bytes:
        fh, mp, recs = self.bundle_files[bidx]
        return self._decompress_dsar_stream(fh, mp, recs, start_off)

    def iter_package_names(self) -> List[str]:
        seen = set()
        out: List[str] = []
        for name in self.db_packages + sorted(self.pkg_items.keys()):
            if name and name not in seen and ".patch" not in name and "." not in name:
                seen.add(name)
                out.append(name)
        return out

    def read_package_toc(self, pkg_name: str) -> Optional[bytes]:
        p = self.data_dir / pkg_name
        if p.is_file():
            with open(p, "rb") as f:
                magic_raw = f.read(12)
                if len(magic_raw) < 12:
                    return None
                magic = struct.unpack_from("<I", magic_raw, 0)[0]
                if magic == PATCH_MAGIC:
                    _, nt, nf = struct.unpack_from("<III", magic_raw, 0)
                    f.seek(0)
                    return f.read(72 + 32 * nt + 80 * nf)
                if magic == DSAR_MAGIC:
                    res = self._read_dsar_table(p)
                    if res:
                        self.loose_dsar[pkg_name] = (p, res[0], res[1])
                        return self._decompress_dsar_stream(f, res[0], res[1], 0)
            return None
        info = self.pkg_items.get(pkg_name)
        if info and info[1]:
            _, boff, bidx = info[1][0]
            if bidx in self.bundle_files and boff in self.bundle_files[bidx][1]:
                return self._get_bundle_res(bidx, boff)
        return None

    def read_package_range(self, pkg_name: str, ranges: Sequence[Tuple[int, int]]) -> Dict[Tuple[int, int], bytes]:
        """Extract exact byte slices (start, size) from a package without decompressing unneeded chunks."""
        if not ranges:
            return {}
        p = self.data_dir / pkg_name
        if p.is_file():
            with open(p, "rb") as f:
                magic = struct.unpack_from("<I", f.read(4), 0)[0]
                if magic == PATCH_MAGIC:
                    res = {}
                    for st, sz in ranges:
                        f.seek(st)
                        res[(st, sz)] = f.read(sz)
                    return res
                if magic == DSAR_MAGIC:
                    tbl = self.loose_dsar.get(pkg_name) or ((p,) + self._read_dsar_table(p))
                    _, mp, recs = tbl
                    raw = bytearray()
                    for _, coff, usz, csz, ctype, _ in recs:
                        f.seek(coff)
                        ch = f.read(csz)
                        if ctype == 3:
                            ch = decompress_lz4(ch, usz)
                        raw.extend(ch)
                    return {(st, sz): bytes(raw[st : st + sz]) for st, sz in ranges}

        bsize, items = self.pkg_items[pkg_name]
        # Map each range to intersecting item spans
        item_spans = []
        for idx, (orig_off, boff, bidx) in enumerate(items):
            nxt = items[idx + 1][0] if idx + 1 < len(items) else bsize
            item_spans.append((orig_off, nxt, boff, bidx))

        needed_items: Dict[int, bytes] = {}
        out: Dict[Tuple[int, int], bytes] = {}
        for st, sz in ranges:
            if sz == 0:
                out[(st, sz)] = b""
                continue
            end = st + sz
            parts = bytearray()
            cur = st
            for idx, (i_st, i_end, boff, bidx) in enumerate(item_spans):
                if i_end <= cur or i_st >= end:
                    continue
                if idx not in needed_items:
                    span_sz = i_end - i_st
                    buf = bytearray()
                    while len(buf) < span_sz:
                        buf.extend(self._get_bundle_res(bidx, boff + len(buf)))
                    needed_items[idx] = bytes(buf)
                iblob = needed_items[idx]
                s0 = cur - i_st
                s1 = min(end, i_end) - i_st
                parts.extend(iblob[s0:s1])
                cur += s1 - s0
                if cur >= end:
                    break
            out[(st, sz)] = bytes(parts)
        return out


# ---------------------------------------------------------------------------
# Pure-Python 4x4 Matrix, Octahedral Normal & Stingray .unit TOC/GPU Codec
# ---------------------------------------------------------------------------

def st_to_mat4(v16: Sequence[float]) -> List[List[float]]:
    """Convert Stingray 16-float row-major matrix to column-vector 4x4 matrix (ToBlenderMatrix)."""
    return [
        [float(v16[0]), float(v16[4]), float(v16[8]), float(v16[12])],
        [float(v16[1]), float(v16[5]), float(v16[9]), float(v16[13])],
        [float(v16[2]), float(v16[6]), float(v16[10]), float(v16[14])],
        [float(v16[3]), float(v16[7]), float(v16[11]), float(v16[15])],
    ]


def mat4_to_st(m: Sequence[Sequence[float]]) -> Tuple[float, ...]:
    """Convert column-vector 4x4 matrix back to Stingray 16-float tuple."""
    return (
        float(m[0][0]), float(m[1][0]), float(m[2][0]), float(m[3][0]),
        float(m[0][1]), float(m[1][1]), float(m[2][1]), float(m[3][1]),
        float(m[0][2]), float(m[1][2]), float(m[2][2]), float(m[3][2]),
        float(m[0][3]), float(m[1][3]), float(m[2][3]), float(m[3][3]),
    )


def mat4_mul(a: Sequence[Sequence[float]], b: Sequence[Sequence[float]]) -> List[List[float]]:
    return [
        [
            a[r][0] * b[0][c] + a[r][1] * b[1][c] + a[r][2] * b[2][c] + a[r][3] * b[3][c]
            for c in range(4)
        ]
        for r in range(4)
    ]


def mat4_inv(m: Sequence[Sequence[float]]) -> List[List[float]]:
    """General 4x4 Gauss-Jordan matrix inverse."""
    aug = [list(m[r]) + [1.0 if r == c else 0.0 for c in range(4)] for r in range(4)]
    for col in range(4):
        piv = max(range(col, 4), key=lambda r: abs(aug[r][col]))
        if abs(aug[piv][col]) < 1e-12:
            raise ValueError("Singular 4x4 matrix")
        if piv != col:
            aug[col], aug[piv] = aug[piv], aug[col]
        div = aug[col][col]
        aug[col] = [x / div for x in aug[col]]
        for r in range(4):
            if r != col and aug[r][col] != 0.0:
                f = aug[r][col]
                aug[r] = [aug[r][k] - f * aug[col][k] for k in range(8)]
    return [row[4:] for row in aug]


def mat4_max_diff(a: Sequence[Sequence[float]], b: Sequence[Sequence[float]]) -> float:
    return max(abs(a[r][c] - b[r][c]) for r in range(4) for c in range(4))


def mat4_transform_point(m: Sequence[Sequence[float]], p: Sequence[float]) -> Tuple[float, float, float]:
    x, y, z = p[0], p[1], p[2]
    return (
        m[0][0] * x + m[0][1] * y + m[0][2] * z + m[0][3],
        m[1][0] * x + m[1][1] * y + m[1][2] * z + m[1][3],
        m[2][0] * x + m[2][1] * y + m[2][2] * z + m[2][3],
    )


def mat4_transform_dir(m: Sequence[Sequence[float]], d: Sequence[float]) -> Tuple[float, float, float]:
    x, y, z = d[0], d[1], d[2]
    nx = m[0][0] * x + m[0][1] * y + m[0][2] * z
    ny = m[1][0] * x + m[1][1] * y + m[1][2] * z
    nz = m[2][0] * x + m[2][1] * y + m[2][2] * z
    ln = math.sqrt(nx * nx + ny * ny + nz * nz)
    if ln > 1e-12:
        return (nx / ln, ny / ln, nz / ln)
    return (0.0, 0.0, 1.0)


def mat4_is_pure_translation(m: Sequence[Sequence[float]], tol: float = 1e-4) -> bool:
    for r in range(3):
        for c in range(3):
            target = 1.0 if r == c else 0.0
            if abs(m[r][c] - target) > tol:
                return False
    return True


def mat4_to_local_transform(local_m: Sequence[Sequence[float]]) -> Tuple[float, ...]:
    """Convert column-vector local 4x4 matrix to 16-float StingrayLocalTransform tuple."""
    c0 = (local_m[0][0], local_m[1][0], local_m[2][0])
    c1 = (local_m[0][1], local_m[1][1], local_m[2][1])
    c2 = (local_m[0][2], local_m[1][2], local_m[2][2])
    sx = math.sqrt(c0[0] * c0[0] + c0[1] * c0[1] + c0[2] * c0[2])
    sy = math.sqrt(c1[0] * c1[0] + c1[1] * c1[1] + c1[2] * c1[2])
    sz = math.sqrt(c2[0] * c2[0] + c2[1] * c2[1] + c2[2] * c2[2])
    # Handle negative determinant parity
    det = (
        c0[0] * (c1[1] * c2[2] - c1[2] * c2[1])
        - c0[1] * (c1[0] * c2[2] - c1[2] * c2[0])
        + c0[2] * (c1[0] * c2[1] - c1[1] * c2[0])
    )
    if det < 0.0:
        sx = -sx
    rx = (c0[0] / sx, c0[1] / sx, c0[2] / sx) if abs(sx) > 1e-12 else (1.0, 0.0, 0.0)
    ry = (c1[0] / sy, c1[1] / sy, c1[2] / sy) if abs(sy) > 1e-12 else (0.0, 1.0, 0.0)
    rz = (c2[0] / sz, c2[1] / sz, c2[2] / sz) if abs(sz) > 1e-12 else (0.0, 0.0, 1.0)
    # rot.x/y/z in StingrayLocalTransform are rows of R^T = columns of R (matching ToLocalTransform & AttachUnitOwnBones)
    return (
        float(rx[0]), float(rx[1]), float(rx[2]),
        float(ry[0]), float(ry[1]), float(ry[2]),
        float(rz[0]), float(rz[1]), float(rz[2]),
        float(local_m[0][3]), float(local_m[1][3]), float(local_m[2][3]),
        float(sx), float(sy), float(sz),
        0.0,
    )


def _sign(v: float) -> float:
    return 1.0 if v >= 0.0 else -1.0


def decode_packed_oct_norm(norm_u32: int) -> Tuple[float, float, float]:
    x = (norm_u32 & 0x3FF) * (2.0 / 1023.0) - 1.0
    y = ((norm_u32 >> 10) & 0x3FF) * (2.0 / 1023.0) - 1.0
    z = 1.0 - abs(x) - abs(y)
    if z < 0.0:
        x, y = (1.0 - abs(y)) * _sign(x), (1.0 - abs(x)) * _sign(y)
    ln = math.sqrt(x * x + y * y + z * z)
    if ln > 1e-12:
        return (x / ln, y / ln, z / ln)
    return (0.0, 0.0, 1.0)


def encode_packed_oct_norm(nx: float, ny: float, nz: float) -> int:
    ln = math.sqrt(nx * nx + ny * ny + nz * nz)
    if ln > 1e-12:
        nx, ny, nz = nx / ln, ny / ln, nz / ln
    l1 = abs(nx) + abs(ny) + abs(nz)
    if l1 <= 1e-12:
        return 0
    x, y = nx / l1, ny / l1
    if nz < 0.0:
        x, y = (1.0 - abs(y)) * _sign(x), (1.0 - abs(x)) * _sign(y)
    ix = max(0, min(1023, int((x + 1.0) * (1023.0 / 2.0))))
    iy = max(0, min(1023, int((y + 1.0) * (1023.0 / 2.0))))
    return ix | (iy << 10)


_COMP_SIZE_NEW = {0: 4, 1: 8, 2: 12, 3: 16, 4: 4, 24: 16, 28: 4, 29: 4, 30: 4, 33: 4, 35: 8}
_COMP_SIZE_OLD = {0: 4, 1: 8, 2: 12, 3: 16, 4: 4, 20: 16, 24: 4, 25: 4, 26: 4, 29: 4, 31: 8}


def _align16(n: int) -> int:
    return ((n + 15) // 16) * 16


@dataclass
class UnitBoneInfo:
    bones_v16: List[Tuple[float, ...]]
    real_indices: List[int]
    remaps: List[List[int]]

    @classmethod
    def from_bytes(cls, block: bytes) -> "UnitBoneInfo":
        num_bones, matrix_off, real_off, fake_off = struct.unpack_from("<4I", block, 0)
        bones_v16 = [
            struct.unpack_from("<16f", block, matrix_off + 64 * i)
            for i in range(num_bones)
        ]
        real_indices = list(struct.unpack_from(f"<{num_bones}I", block, real_off)) if num_bones else []
        nremaps = struct.unpack_from("<I", block, fake_off)[0]
        roffs = []
        rcnts = []
        for i in range(nremaps):
            ro, rc = struct.unpack_from("<2I", block, fake_off + 4 + 8 * i)
            roffs.append(ro)
            rcnts.append(rc)
        remaps = [
            list(struct.unpack_from(f"<{rc}I", block, fake_off + ro)) if rc else []
            for ro, rc in zip(roffs, rcnts)
        ]
        return cls(bones_v16, real_indices, remaps)

    def to_bytes(self) -> bytes:
        nb = len(self.bones_v16)
        matrix_off = 16
        real_off = matrix_off + 64 * nb
        fake_off = real_off + 4 * nb
        out = bytearray()
        out.extend(struct.pack("<4I", nb, matrix_off, real_off, fake_off))
        for v16 in self.bones_v16:
            out.extend(struct.pack("<16f", *v16))
        if nb:
            out.extend(struct.pack(f"<{nb}I", *self.real_indices))
        nremaps = len(self.remaps)
        out.extend(struct.pack("<I", nremaps))
        cur_rel = 4 + 8 * nremaps
        for rm in self.remaps:
            out.extend(struct.pack("<2I", cur_rel, len(rm)))
            cur_rel += 4 * len(rm)
        for rm in self.remaps:
            if rm:
                out.extend(struct.pack(f"<{len(rm)}I", *rm))
        return bytes(out)


@dataclass
class UnitStreamInfo:
    components: List[Tuple[int, int, int, int]]  # (type, format, offset_in_stride, size)
    num_vertices: int
    vertex_stride: int
    vb_offset: int
    vb_size: int


@dataclass
class UnitMeshInfo:
    mesh_id: int
    transform_index: int
    lod_index: int
    stream_index: int
    sections: List[Tuple[int, int, int, int, int, int]]  # mat_idx, voff, nverts, ioff, nidx, grp_idx
    rel_in_tail: int  # offset of this MeshInfo start relative to tail_start


class UnitTocFile:
    """Lossless pure-Python reader/writer for Stingray .unit TOC payloads."""

    def __init__(self, raw: bytes):
        if len(raw) < 0x80:
            raise ValueError(f"Unit TOC too small ({len(raw)} bytes)")
        self.raw = raw
        (
            self.unk_ref1,
            self.bones_ref,
            self.composite_ref,
            self.unk_ref2,
            self.sm_ref,
            self.header_data1,
            self.version,
        ) = struct.unpack_from("<QQQQQII", raw, 0)
        (
            self.lod_group_list_offset,
            self.transform_info_offset,
            self.light_list_offset,
            self.unk_pre_light_list_offset,
            self.wwise_callback_offset,
        ) = struct.unpack_from("<5I", raw, 0x30)
        self.header_data2 = raw[0x44:0x4C]
        (
            self.customization_info_offset,
            self.unk_header_offset1,
            self.connecting_bone_hash_offset,
            self.bone_info_offset,
            self.stream_info_offset,
            self.ending_offset,
            self.mesh_info_offset,
        ) = struct.unpack_from("<7I", raw, 0x4C)
        self.header_unk, self.materials_offset = struct.unpack_from("<QI", raw, 0x68)
        self.header_pad12 = raw[0x74:0x80]

        self.wwise_blob = b""
        if self.wwise_callback_offset > 0:
            end_w = self.unk_pre_light_list_offset if self.unk_pre_light_list_offset > 0 else self.light_list_offset
            self.wwise_blob = raw[self.wwise_callback_offset : end_w]

        self.pre_light_blob = b""
        if self.unk_pre_light_list_offset > 0:
            self.pre_light_blob = raw[self.unk_pre_light_list_offset : self.light_list_offset]

        # LightList
        ll_off = self.light_list_offset
        self.light_count = struct.unpack_from("<I", raw, ll_off)[0]
        self.light_unk0 = raw[ll_off + 4 : ll_off + 16]
        self.lights_raw: List[bytearray] = [
            bytearray(raw[ll_off + 16 + 112 * i : ll_off + 16 + 112 * (i + 1)])
            for i in range(self.light_count)
        ]

        # LOD Group List blob (between LightList and next section)
        lod_start = self.lod_group_list_offset if self.lod_group_list_offset > 0 else (ll_off + 16 + 112 * self.light_count)
        lod_end = min(
            [
                x
                for x in (
                    self.transform_info_offset,
                    self.customization_info_offset,
                    self.unk_header_offset1,
                    self.connecting_bone_hash_offset,
                    self.bone_info_offset,
                    self.stream_info_offset,
                    self.mesh_info_offset,
                    len(raw),
                )
                if x > 0
            ]
        )
        self.lod_group_blob = raw[lod_start:lod_end]

        # TransformInfo
        self.tr_pad12 = b"\x00" * 12
        self.local_transforms: List[Tuple[float, ...]] = []
        self.matrices_v16: List[Tuple[float, ...]] = []
        self.transform_entries: List[Tuple[int, int]] = []  # (increment, parent_bone)
        self.name_hashes: List[int] = []
        if self.transform_info_offset > 0:
            t0 = self.transform_info_offset
            ntr = struct.unpack_from("<I", raw, t0)[0]
            self.tr_pad12 = raw[t0 + 4 : t0 + 16]
            lt_base = t0 + 16
            mat_base = lt_base + 64 * ntr
            ent_base = mat_base + 64 * ntr
            hash_base = ent_base + 4 * ntr
            self.local_transforms = [struct.unpack_from("<16f", raw, lt_base + 64 * i) for i in range(ntr)]
            self.matrices_v16 = [struct.unpack_from("<16f", raw, mat_base + 64 * i) for i in range(ntr)]
            self.transform_entries = [struct.unpack_from("<HH", raw, ent_base + 4 * i) for i in range(ntr)]
            self.name_hashes = list(struct.unpack_from(f"<{ntr}I", raw, hash_base)) if ntr else []

        def _after_tr_end(off: int) -> int:
            return min(
                [
                    x
                    for x in (
                        self.unk_header_offset1 if off < self.unk_header_offset1 else 0,
                        self.connecting_bone_hash_offset if off < self.connecting_bone_hash_offset else 0,
                        self.bone_info_offset if off < self.bone_info_offset else 0,
                        self.stream_info_offset if off < self.stream_info_offset else 0,
                        self.mesh_info_offset if off < self.mesh_info_offset else 0,
                        len(raw),
                    )
                    if x > 0
                ]
            )

        self.customization_blob = (
            raw[self.customization_info_offset : _after_tr_end(self.customization_info_offset)]
            if self.customization_info_offset > 0
            else b""
        )
        self.unk_header1_blob = (
            raw[self.unk_header_offset1 : _after_tr_end(self.unk_header_offset1)]
            if self.unk_header_offset1 > 0
            else b""
        )
        self.connecting_bone_blob = (
            raw[self.connecting_bone_hash_offset : _after_tr_end(self.connecting_bone_hash_offset)]
            if self.connecting_bone_hash_offset > 0
            else b""
        )

        # Tail start (StreamInfo or MeshInfo)
        tail_cands = [x for x in (self.stream_info_offset, self.mesh_info_offset) if x > 0]
        self.tail_start = min(tail_cands) if tail_cands else len(raw)

        # BoneInfoArray
        self.bone_infos: List[UnitBoneInfo] = []
        if self.bone_info_offset > 0:
            bi0 = self.bone_info_offset
            nbi = struct.unpack_from("<I", raw, bi0)[0]
            bi_offs = list(struct.unpack_from(f"<{nbi}I", raw, bi0 + 4)) if nbi else []
            for j in range(nbi):
                bs = bi0 + bi_offs[j]
                be = (bi0 + bi_offs[j + 1]) if j + 1 < nbi else self.tail_start
                self.bone_infos.append(UnitBoneInfo.from_bytes(raw[bs:be]))

        # StreamInfoArray
        self.stream_infos: List[UnitStreamInfo] = []
        if self.stream_info_offset > 0:
            si0 = self.stream_info_offset
            nsi = struct.unpack_from("<I", raw, si0)[0]
            soffs = list(struct.unpack_from(f"<{nsi}I", raw, si0 + 4)) if nsi else []
            size_lut = _COMP_SIZE_OLD if self.version == 10800437 else _COMP_SIZE_NEW
            for j in range(nsi):
                ss = si0 + soffs[j]
                ncomp = struct.unpack_from("<Q", raw, ss + 328)[0]
                _, _, nvert, stride, _, _ = struct.unpack_from("<QQIIQQ", raw, ss + 336)
                _, _, _, _, _, _ = struct.unpack_from("<QQIIQQ", raw, ss + 376)
                vb_off, vb_sz, _, _ = struct.unpack_from("<4I", raw, ss + 416)
                comps: List[Tuple[int, int, int, int]] = []
                cur_comp_off = 0
                for c in range(ncomp):
                    ctype, cfmt, cidx, _ = struct.unpack_from("<IIIQ", raw, ss + 8 + 20 * c)
                    csz = size_lut.get(cfmt, 0)
                    comps.append((ctype, cfmt, cur_comp_off, csz))
                    cur_comp_off += csz
                self.stream_infos.append(UnitStreamInfo(comps, nvert, stride, vb_off, vb_sz))

        # MeshInfoArray
        self.mesh_infos: List[UnitMeshInfo] = []
        if self.mesh_info_offset > 0:
            mi0 = self.mesh_info_offset
            nm = struct.unpack_from("<I", raw, mi0)[0]
            moffs = list(struct.unpack_from(f"<{nm}I", raw, mi0 + 4)) if nm else []
            for j in range(nm):
                ms = mi0 + moffs[j]
                mesh_id = struct.unpack_from("<I", raw, ms + 40)[0]
                ti, _, lod, si = struct.unpack_from("<IIiI", raw, ms + 48)
                nmat, mat_off, _, nsec, sec_off = struct.unpack_from("<IIQII", raw, ms + 104)
                secs = [
                    struct.unpack_from("<6I", raw, ms + sec_off + 24 * s)
                    for s in range(nsec)
                ]
                self.mesh_infos.append(
                    UnitMeshInfo(mesh_id, ti, lod, si, secs, ms - self.tail_start)
                )

        self.tail_blob = bytearray(raw[self.tail_start:])

    @classmethod
    def from_bytes(cls, data: bytes) -> "UnitTocFile":
        return cls(data)

    def to_bytes(self) -> bytes:
        out = bytearray(0x80)
        # Keep tail synchronized with updated MeshInfo.transform_index
        tail = bytearray(self.tail_blob)
        for mi in self.mesh_infos:
            struct.pack_into("<I", tail, mi.rel_in_tail + 48, mi.transform_index)

        cur = 0x80
        if self.wwise_callback_offset > 0:
            wwise_off = cur
            out.extend(self.wwise_blob)
            cur = len(out)
        else:
            wwise_off = 0

        if self.unk_pre_light_list_offset > 0:
            pre_light_off = cur
            out.extend(self.pre_light_blob)
            cur = len(out)
        else:
            pre_light_off = 0

        light_off = cur
        out.extend(struct.pack("<I", len(self.lights_raw)))
        out.extend(self.light_unk0)
        for lr in self.lights_raw:
            out.extend(lr)

        if self.lod_group_list_offset > 0:
            lod_off = len(out)
        else:
            lod_off = 0
        out.extend(self.lod_group_blob)

        if self.transform_info_offset > 0:
            tr_off = len(out)
            ntr = len(self.name_hashes)
            out.extend(struct.pack("<I", ntr))
            out.extend(self.tr_pad12)
            for lt in self.local_transforms:
                out.extend(struct.pack("<16f", *lt))
            for m16 in self.matrices_v16:
                out.extend(struct.pack("<16f", *m16))
            for inc, par in self.transform_entries:
                out.extend(struct.pack("<HH", inc, par))
            if ntr:
                out.extend(struct.pack(f"<{ntr}I", *self.name_hashes))
            pad = _align16(len(out)) - len(out)
            if pad:
                out.extend(bytearray(pad))
        else:
            tr_off = 0

        if self.customization_info_offset > 0:
            cust_off = len(out)
            out.extend(self.customization_blob)
        else:
            cust_off = 0

        if self.unk_header_offset1 > 0:
            uh1_off = len(out)
            out.extend(self.unk_header1_blob)
        else:
            uh1_off = 0

        if self.connecting_bone_hash_offset > 0:
            conn_off = len(out)
            out.extend(self.connecting_bone_blob)
        else:
            conn_off = 0

        if self.bone_info_offset > 0:
            bi_off = len(out)
            nbi = len(self.bone_infos)
            out.extend(struct.pack("<I", nbi))
            offs_pos = len(out)
            out.extend(bytearray(4 * nbi))
            bi_offs = []
            for bi in self.bone_infos:
                bi_offs.append(len(out) - bi_off)
                out.extend(bi.to_bytes())
            if nbi:
                struct.pack_into(f"<{nbi}I", out, offs_pos, *bi_offs)
            pad = _align16(len(out)) - len(out)
            if pad:
                out.extend(bytearray(pad))
        else:
            bi_off = 0

        new_tail_start = len(out)
        delta = new_tail_start - self.tail_start
        out.extend(tail)

        si_off = (self.stream_info_offset + delta) if self.stream_info_offset > 0 else 0
        mi_off = (self.mesh_info_offset + delta) if self.mesh_info_offset > 0 else 0
        mat_off = (self.materials_offset + delta) if self.materials_offset > 0 else 0
        end_off = (self.ending_offset + delta) if self.ending_offset > 0 else 0

        struct.pack_into(
            "<QQQQQII",
            out,
            0,
            self.unk_ref1,
            self.bones_ref,
            self.composite_ref,
            self.unk_ref2,
            self.sm_ref,
            self.header_data1,
            self.version,
        )
        struct.pack_into("<5I", out, 0x30, lod_off, tr_off, light_off, pre_light_off, wwise_off)
        out[0x44:0x4C] = self.header_data2
        struct.pack_into("<7I", out, 0x4C, cust_off, uh1_off, conn_off, bi_off, si_off, end_off, mi_off)
        struct.pack_into("<QI", out, 0x68, self.header_unk, mat_off)
        out[0x74:0x80] = self.header_pad12
        return bytes(out)

    def _recompute_bone_infos(self, force_lods: Optional[set] = None) -> int:
        """Recompute BoneInfo.Bones inverse bind matrices matching HD2SDK unit.py L2089-2100."""
        lod_to_mesh_ti: Dict[int, int] = {}
        for mi in self.mesh_infos:
            if mi.lod_index >= 0 and mi.lod_index not in lod_to_mesh_ti:
                lod_to_mesh_ti[mi.lod_index] = mi.transform_index
        mat_cache: Dict[int, List[List[float]]] = {}

        def _get_m(ti: int) -> List[List[float]]:
            m = mat_cache.get(ti)
            if m is None:
                m = st_to_mat4(self.matrices_v16[ti])
                mat_cache[ti] = m
            return m

        updated = 0
        for lod_idx, bi in enumerate(self.bone_infos):
            if force_lods is not None and lod_idx not in force_lods:
                continue
            mesh_ti = lod_to_mesh_ti.get(lod_idx)
            if mesh_ti is None:
                continue
            m_mesh = _get_m(mesh_ti)
            new_bones: List[Tuple[float, ...]] = []
            for bone_ti in bi.real_indices:
                m_bone = _get_m(bone_ti)
                # Bones[k] = transpose(inverse(inverse(M_mesh) @ M_bone)) == st(inverse(M_bone) @ M_mesh)
                inv_bind = mat4_to_st(mat4_mul(mat4_inv(m_bone), m_mesh))
                new_bones.append(inv_bind)
            bi.bones_v16 = new_bones
            updated += 1
        return updated

    def is_embedded_cha_avatar(self, target_cha: "UnitTocFile") -> bool:
        """Return True if this unit embeds the cha_avatar ('55') master skeleton."""
        ntr = len(self.name_hashes)
        if ntr < 80 or not target_cha.name_hashes:
            return False
        cha_mesh_tis = {mi.transform_index for mi in target_cha.mesh_infos}
        cha_skel_hashes = {
            h for idx, h in enumerate(target_cha.name_hashes) if idx not in cha_mesh_tis
        }
        if not cha_skel_hashes:
            return False
        mod_set = set(self.name_hashes)
        overlap = len(cha_skel_hashes & mod_set)
        return overlap >= max(80, int(len(cha_skel_hashes) * 0.80))

    def detect_cha_avatar_diff(self, target_cha: "UnitTocFile") -> Optional[Tuple[int, int]]:
        """Check whether embedded cha_avatar skeleton needs updating.

        Returns None if unit does not embed cha_avatar or is already up-to-date;
        otherwise returns (missing_bone_count, changed_node_count).
        """
        if not self.is_embedded_cha_avatar(target_cha):
            return None
        mod_mesh_tis = {mi.transform_index for mi in self.mesh_infos}
        cha_mesh_tis = {mi.transform_index for mi in target_cha.mesh_infos}
        mod_by_hash: Dict[int, int] = {}
        for i, h in enumerate(self.name_hashes):
            mod_by_hash.setdefault(h, i)

        missing = 0
        changed = 0
        for ci, ch in enumerate(target_cha.name_hashes):
            if ci in cha_mesh_tis:
                # e.g. g_body in cha_avatar: only check if present & unused by mod meshes
                mi_idx = mod_by_hash.get(ch)
                if mi_idx is None:
                    continue
            else:
                mi_idx = mod_by_hash.get(ch)
                if mi_idx is None:
                    missing += 1
                    continue
            if mi_idx in mod_mesh_tis:
                continue
            c_mat = st_to_mat4(target_cha.matrices_v16[ci])
            m_mat = st_to_mat4(self.matrices_v16[mi_idx])
            if mat4_max_diff(c_mat, m_mat) > 1e-4:
                changed += 1
                continue
            c_par_h = target_cha.name_hashes[target_cha.transform_entries[ci][1]]
            m_par_h = self.name_hashes[self.transform_entries[mi_idx][1]]
            if c_par_h != m_par_h:
                changed += 1
        if missing == 0 and changed == 0:
            return None
        return (missing, changed)

    def update_embedded_cha_avatar(self, target_cha: "UnitTocFile") -> Tuple[int, int]:
        """Migrate embedded pre-update cha_avatar skeleton to target_cha.

        Returns (added_count, updated_count).
        """
        if not self.is_embedded_cha_avatar(target_cha):
            return (0, 0)
        mod_mesh_tis = {mi.transform_index for mi in self.mesh_infos}
        cha_mesh_tis = {mi.transform_index for mi in target_cha.mesh_infos}
        cha_by_hash: Dict[int, int] = {}
        for ci, h in enumerate(target_cha.name_hashes):
            cha_by_hash.setdefault(h, ci)

        # Build mutable node records: [old_idx, hash, lt16, mat16, inc, parent_hash, is_cha_updated]
        nodes: List[List[object]] = []
        for i in range(len(self.name_hashes)):
            h = self.name_hashes[i]
            lt = self.local_transforms[i]
            mat = self.matrices_v16[i]
            inc, p_idx = self.transform_entries[i]
            p_hash = self.name_hashes[p_idx]
            nodes.append([i, h, lt, mat, inc, p_hash, False])

        updated = 0
        present_hashes = {self.name_hashes[i] for i in range(len(self.name_hashes))}
        for node in nodes:
            old_i = int(node[0])
            h = int(node[1])
            if old_i in mod_mesh_tis or h not in cha_by_hash:
                continue
            ci = cha_by_hash[h]
            c_mat = st_to_mat4(target_cha.matrices_v16[ci])
            m_mat = st_to_mat4(node[3])  # type: ignore[arg-type]
            c_par_h = target_cha.name_hashes[target_cha.transform_entries[ci][1]]
            m_par_h = int(node[5])
            if mat4_max_diff(c_mat, m_mat) > 1e-4 or c_par_h != m_par_h:
                updated += 1
            node[2] = target_cha.local_transforms[ci]
            node[3] = target_cha.matrices_v16[ci]
            node[4] = target_cha.transform_entries[ci][0]
            node[5] = c_par_h
            node[6] = True

        # Insert missing skeleton bones in topological order right after their parent (or sibling)
        added = 0
        for ci, ch in enumerate(target_cha.name_hashes):
            if ci in cha_mesh_tis or ch in present_hashes:
                continue
            c_par_h = target_cha.name_hashes[target_cha.transform_entries[ci][1]]
            ins_pos = len(nodes)
            for idx, nd in enumerate(nodes):
                if nd[1] == c_par_h:
                    ins_pos = idx + 1
                    break
            # Advance past already-present children whose sibling order precedes ci in target_cha
            while ins_pos < len(nodes) and nodes[ins_pos][5] == c_par_h:
                sib_ci = cha_by_hash.get(int(nodes[ins_pos][1]))
                if sib_ci is not None and sib_ci < ci:
                    ins_pos += 1
                else:
                    break
            new_node = [
                -1,
                ch,
                target_cha.local_transforms[ci],
                target_cha.matrices_v16[ci],
                target_cha.transform_entries[ci][0],
                c_par_h,
                True,
            ]
            nodes.insert(ins_pos, new_node)
            present_hashes.add(ch)
            added += 1

        if added == 0 and updated == 0:
            return (0, 0)

        self._finalize_rebuild_from_nodes(nodes, mod_mesh_tis)
        return (added, updated)

    def _finalize_rebuild_from_nodes(
        self,
        nodes: List[List[object]],
        mod_mesh_tis: set,
        *,
        removed_parent_redirect: Optional[Dict[int, int]] = None,
        reparented_old_indices: Optional[set] = None,
    ) -> None:
        """Rebuild transform tables, propagate shifted parents, remap index tables, and recompute BoneInfo."""
        old_to_new: Dict[int, int] = {}
        new_by_hash: Dict[int, int] = {}
        for ni, nd in enumerate(nodes):
            old_i = int(nd[0])
            if old_i >= 0:
                old_to_new[old_i] = ni
            new_by_hash.setdefault(int(nd[1]), ni)

        if removed_parent_redirect:
            for old_rm, old_surv in removed_parent_redirect.items():
                if old_surv in old_to_new:
                    old_to_new[old_rm] = old_to_new[old_surv]

        # Update any custom non-cha child attached to a shifted cha parent so its world matrix stays consistent
        changed_hashes = {int(nd[1]) for nd in nodes if nd[6]}
        for ni, nd in enumerate(nodes):
            old_i = int(nd[0])
            if old_i >= 0 and not nd[6] and old_i not in mod_mesh_tis:
                p_h = int(nd[5])
                if p_h in changed_hashes:
                    p_ni = new_by_hash[p_h]
                    m_par = st_to_mat4(nodes[p_ni][3])  # type: ignore[arg-type]
                    c_lt = nd[2]  # type: ignore[assignment]
                    rx, ry, rz = c_lt[0:3], c_lt[3:6], c_lt[6:9]
                    px, py, pz = c_lt[9:12]
                    sx, sy, sz = c_lt[12:15]
                    m_loc = [
                        [rx[0] * sx, ry[0] * sy, rz[0] * sz, px],
                        [rx[1] * sx, ry[1] * sy, rz[1] * sz, py],
                        [rx[2] * sx, ry[2] * sy, rz[2] * sz, pz],
                        [0.0, 0.0, 0.0, 1.0],
                    ]
                    nd[3] = mat4_to_st(mat4_mul(m_par, m_loc))

        # Recompute local transforms for surviving children whose parent was removed/redirected
        if reparented_old_indices:
            for nd in nodes:
                old_i = int(nd[0])
                if old_i in reparented_old_indices and not nd[6]:
                    p_h = int(nd[5])
                    p_ni = new_by_hash.get(p_h, 0)
                    m_node = st_to_mat4(nd[3])  # type: ignore[arg-type]
                    m_par = st_to_mat4(nodes[p_ni][3])  # type: ignore[arg-type]
                    nd[2] = mat4_to_local_transform(m_node, m_par)

        new_lt: List[Tuple[float, ...]] = []
        new_mat: List[Tuple[float, ...]] = []
        new_ent: List[Tuple[int, int]] = []
        new_hashes: List[int] = []
        repar = reparented_old_indices or set()
        for nd in nodes:
            old_i = int(nd[0])
            new_lt.append(nd[2])  # type: ignore[arg-type]
            new_mat.append(nd[3])  # type: ignore[arg-type]
            new_hashes.append(int(nd[1]))
            if nd[6] or old_i in repar:
                p_ni = new_by_hash.get(int(nd[5]), 0)
            elif old_i >= 0:
                old_par = self.transform_entries[old_i][1]
                p_ni = old_to_new.get(old_par, new_by_hash.get(int(nd[5]), 0))
            else:
                p_ni = new_by_hash.get(int(nd[5]), 0)
            new_ent.append((int(nd[4]), p_ni))

        self.local_transforms = new_lt
        self.matrices_v16 = new_mat
        self.transform_entries = new_ent
        self.name_hashes = new_hashes

        for mi in self.mesh_infos:
            mi.transform_index = old_to_new[mi.transform_index]
        for bi in self.bone_infos:
            bi.real_indices = [old_to_new[idx] for idx in bi.real_indices]
        for lr in self.lights_raw:
            old_bi = struct.unpack_from("<I", lr, 4)[0]
            if old_bi in old_to_new:
                struct.pack_into("<I", lr, 4, old_to_new[old_bi])

        self._recompute_bone_infos()

    def detect_cha_avatar_reverse_diff(
        self,
        ref_cha: "UnitTocFile",
        added_bone_hashes: Sequence[int],
        node_overrides: Optional[Dict[int, Tuple[Tuple[float, ...], Tuple[float, ...]]]] = None,
    ) -> Optional[Tuple[int, int]]:
        """Check whether embedded new cha_avatar skeleton needs reverse downgrade to legacy layout.

        Returns None if unit does not embed cha_avatar or is already downgraded;
        otherwise returns (extra_bone_count, override_node_count).
        """
        if not self.is_embedded_cha_avatar(ref_cha):
            return None
        mod_mesh_tis = {mi.transform_index for mi in self.mesh_infos}
        added_set = set(added_bone_hashes)
        overrides = node_overrides or {}

        removed = 0
        restored = 0
        for i, h in enumerate(self.name_hashes):
            if i in mod_mesh_tis:
                continue
            if h in added_set:
                removed += 1
                continue
            ov = overrides.get(h)
            if ov is not None:
                ov_lt, ov_mat = ov
                lt_diff = max(abs(a - b) for a, b in zip(self.local_transforms[i], ov_lt))
                if lt_diff > 1e-4 or mat4_max_diff(st_to_mat4(self.matrices_v16[i]), st_to_mat4(ov_mat)) > 1e-4:
                    restored += 1
        if removed == 0 and restored == 0:
            return None
        return (removed, restored)

    def downgrade_embedded_cha_avatar(
        self,
        ref_cha: "UnitTocFile",
        added_bone_hashes: Sequence[int],
        node_overrides: Optional[Dict[int, Tuple[Tuple[float, ...], Tuple[float, ...]]]] = None,
    ) -> Tuple[int, int]:
        """Downgrade embedded new cha_avatar skeleton back to legacy layout.

        Returns (removed_count, restored_count).
        """
        if not self.is_embedded_cha_avatar(ref_cha):
            return (0, 0)
        mod_mesh_tis = {mi.transform_index for mi in self.mesh_infos}
        added_set = set(added_bone_hashes)
        overrides = node_overrides or {}

        rm_indices = {
            i for i, h in enumerate(self.name_hashes)
            if i not in mod_mesh_tis and h in added_set
        }
        removed_parent_redirect: Dict[int, int] = {}
        for rm_i in rm_indices:
            cur = self.transform_entries[rm_i][1]
            seen = {rm_i}
            while cur in rm_indices and cur not in seen and 0 <= cur < len(self.transform_entries):
                seen.add(cur)
                nxt = self.transform_entries[cur][1]
                if nxt == cur:
                    cur = 0
                    break
                cur = nxt
            if cur in rm_indices or cur < 0 or cur >= len(self.name_hashes):
                cur = 0
            removed_parent_redirect[rm_i] = cur

        nodes: List[List[object]] = []
        reparented: set = set()
        restored = 0
        for i, h in enumerate(self.name_hashes):
            if i in rm_indices:
                continue
            lt = self.local_transforms[i]
            mat = self.matrices_v16[i]
            inc, p_idx = self.transform_entries[i]
            if p_idx in rm_indices:
                p_idx = removed_parent_redirect[p_idx]
                reparented.add(i)
            p_hash = self.name_hashes[p_idx]
            is_ov = False
            if i not in mod_mesh_tis and h in overrides:
                ov_lt, ov_mat = overrides[h]
                lt_diff = max(abs(a - b) for a, b in zip(lt, ov_lt))
                if lt_diff > 1e-4 or mat4_max_diff(st_to_mat4(mat), st_to_mat4(ov_mat)) > 1e-4:
                    restored += 1
                lt = ov_lt
                mat = ov_mat
                is_ov = True
            nodes.append([i, h, lt, mat, inc, p_hash, is_ov])

        removed = len(rm_indices)
        if removed == 0 and restored == 0:
            return (0, 0)

        self._finalize_rebuild_from_nodes(
            nodes,
            mod_mesh_tis,
            removed_parent_redirect=removed_parent_redirect,
            reparented_old_indices=reparented,
        )
        return (removed, restored)

    def _find_matching_vanilla_mesh(self, mod_mi: UnitMeshInfo, van_unit: "UnitTocFile") -> Optional[UnitMeshInfo]:
        for vmi in van_unit.mesh_infos:
            if vmi.mesh_id == mod_mi.mesh_id:
                return vmi
        mod_hash = self.name_hashes[mod_mi.transform_index] if mod_mi.transform_index < len(self.name_hashes) else None
        if mod_hash is not None:
            for vmi in van_unit.mesh_infos:
                if vmi.transform_index < len(van_unit.name_hashes) and van_unit.name_hashes[vmi.transform_index] == mod_hash:
                    return vmi
        # Fallback for mods that renamed their mesh nodes (Blender duplicate names such as
        # "g_helmet.001", custom object names, ...): when the vanilla unit has exactly one render
        # mesh on the same LOD level, that mesh is unambiguous, so use it instead of skipping.
        if mod_mi.lod_index >= 0:
            same_lod = [vmi for vmi in van_unit.mesh_infos if vmi.lod_index == mod_mi.lod_index]
            if len(same_lod) == 1:
                return same_lod[0]
        return None

    def count_unmatched_render_meshes(self, van_unit: "UnitTocFile") -> int:
        """Render meshes (lod >= 0) that have no vanilla counterpart, so their origin cannot be compared.

        ``_find_matching_vanilla_mesh`` needs either the same ``mesh_id`` or the same node hash.
        Armor mods that rename their mesh nodes (e.g. a custom ``g_body`` clone) end up unmatched and
        are silently skipped by the origin pass; this helper lets the caller surface that instead.
        """
        count = 0
        for mi in self.mesh_infos:
            if mi.lod_index < 0:
                continue
            if self._find_matching_vanilla_mesh(mi, van_unit) is None:
                count += 1
        return count

    def find_origin_mismatches(
        self,
        van_unit: "UnitTocFile",
        tol: float = 1e-4,
    ) -> List[Tuple[UnitMeshInfo, UnitMeshInfo, List[List[float]], List[List[float]]]]:
        """Find render meshes (and non-bone-parented culling meshes) whose origin differs from van_unit."""
        out: List[Tuple[UnitMeshInfo, UnitMeshInfo, List[List[float]], List[List[float]]]] = []
        for mi in self.mesh_infos:
            vmi = self._find_matching_vanilla_mesh(mi, van_unit)
            if vmi is None:
                continue
            if mi.lod_index < 0:
                # Skip bone-parented culling boxes only when the parent bone itself differs (e.g. skeleton rig offset)
                p_idx = self.transform_entries[mi.transform_index][1]
                p_hash = self.name_hashes[p_idx] if p_idx < len(self.name_hashes) else None
                is_container = False
                if p_idx == mi.transform_index or mi.transform_index <= 2:
                    is_container = True
                elif p_hash in van_unit.name_hashes:
                    vp_idx = van_unit.name_hashes.index(p_hash)
                    if mat4_max_diff(st_to_mat4(self.matrices_v16[p_idx]), st_to_mat4(van_unit.matrices_v16[vp_idx])) <= tol:
                        is_container = True
                if not is_container:
                    continue
            m_mod = st_to_mat4(self.matrices_v16[mi.transform_index])
            m_van = st_to_mat4(van_unit.matrices_v16[vmi.transform_index])
            if mat4_max_diff(m_mod, m_van) > tol:
                out.append((mi, vmi, m_mod, m_van))
        return out

    def reconfirm_origins(
        self,
        van_unit: "UnitTocFile",
        gpu_buf: Optional[bytearray],
        gpu_offset: int = 0,
        tol: float = 1e-4,
    ) -> Tuple[int, int, bool]:
        """Align mismatched mesh origins to van_unit while keeping world geometry & skinning identical.

        Returns (meshes_fixed, verts_shifted, gpu_modified).
        """
        mismatches = self.find_origin_mismatches(van_unit, tol=tol)
        if not mismatches:
            return (0, 0, False)

        # Verify GPU buffer availability if any mismatched mesh has vertices
        for mi, _, _, _ in mismatches:
            if not mi.sections or mi.sections[0][2] == 0:
                continue
            if gpu_buf is None or mi.stream_index >= len(self.stream_infos):
                raise RuntimeError("Missing GPU resource buffer required to preserve vertices during origin move")
            si = self.stream_infos[mi.stream_index]
            v_off, v_cnt = mi.sections[0][1], mi.sections[0][2]
            end_byte = gpu_offset + si.vb_offset + (v_off + v_cnt) * si.vertex_stride
            if end_byte > len(gpu_buf):
                raise RuntimeError(
                    f"GPU resource buffer truncated ({len(gpu_buf)} < {end_byte}) for stream {mi.stream_index}"
                )

        shifted_slices = set()
        verts_shifted = 0
        gpu_modified = False
        affected_lods = set()

        for mi, vmi, m_mod, m_van in mismatches:
            m_delta = mat4_mul(mat4_inv(m_van), m_mod)
            pure_trans = mat4_is_pure_translation(m_delta, tol=1e-4)

            if mi.sections and mi.sections[0][2] > 0 and gpu_buf is not None and mi.stream_index < len(self.stream_infos):
                si = self.stream_infos[mi.stream_index]
                v_off, v_cnt = mi.sections[0][1], mi.sections[0][2]
                skey = (mi.stream_index, v_off, v_cnt)
                if skey not in shifted_slices:
                    shifted_slices.add(skey)
                    pos_comp = next((c for c in si.components if c[0] == 0 and c[1] == 2), None)
                    if pos_comp is None:
                        raise RuntimeError(f"Unsupported position stream format in stream {mi.stream_index}")
                    pos_off = pos_comp[2]
                    norm_comp = None if pure_trans else next((c for c in si.components if c[0] == 1 and c[1] in (26, 30)), None)
                    base = gpu_offset + si.vb_offset
                    for v in range(v_cnt):
                        vo = base + (v_off + v) * si.vertex_stride
                        xyz = struct.unpack_from("<3f", gpu_buf, vo + pos_off)
                        nxyz = mat4_transform_point(m_delta, xyz)
                        struct.pack_into("<3f", gpu_buf, vo + pos_off, *nxyz)
                        if norm_comp is not None:
                            raw_n = struct.unpack_from("<I", gpu_buf, vo + norm_comp[2])[0]
                            dnorm = decode_packed_oct_norm(raw_n)
                            rnorm = mat4_transform_dir(m_delta, dnorm)
                            struct.pack_into("<I", gpu_buf, vo + norm_comp[2], encode_packed_oct_norm(*rnorm))
                    verts_shifted += v_cnt
                    gpu_modified = True

            # Update mesh transform matrix & local transform relative to parent
            ti = mi.transform_index
            self.matrices_v16[ti] = van_unit.matrices_v16[vmi.transform_index]
            p_idx = self.transform_entries[ti][1]
            m_par = st_to_mat4(self.matrices_v16[p_idx]) if p_idx != ti else [[1.0 if r == c else 0.0 for c in range(4)] for r in range(4)]
            self.local_transforms[ti] = mat4_to_local_transform(mat4_mul(mat4_inv(m_par), m_van))
            if mi.lod_index >= 0:
                affected_lods.add(mi.lod_index)

        if affected_lods:
            self._recompute_bone_infos(force_lods=affected_lods)

        return (len(mismatches), verts_shifted, gpu_modified)
