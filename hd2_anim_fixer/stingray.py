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

    def needs_ik_repair(
        self,
        vanilla_sm: Optional["StateMachineAsset"],
        candidates: Sequence[Tuple[int, List[Optional[int]]]],
    ) -> Optional[Tuple[int, List[Optional[int]]]]:
        """Detect stale pre-update bone indices in unk02 HKIK chains when BlendMasks were already updated."""
        if vanilla_sm is None or not self.unk02_blob or not vanilla_sm.unk02_blob:
            return None
        mod_entries = self._parse_unk02_ik_entries(self.unk02_blob)
        van_entries = self._parse_unk02_ik_entries(vanilla_sm.unk02_blob)
        if not mod_entries or not van_entries:
            return None
        van_by_key: Dict[Tuple[int, int], List[int]] = {
            (ik_t, nh): bones for _, ik_t, nh, _, bones in van_entries
        }
        comparable = [
            (bones, van_by_key[(ik_t, nh)])
            for _, ik_t, nh, _, bones in mod_entries
            if (ik_t, nh) in van_by_key
        ]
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
    ) -> None:
        """Remap initial states and keyframe bone indices in-place."""
        new_to_old: Dict[int, int] = {}
        for oi, ni in enumerate(old_to_new):
            if ni is not None:
                new_to_old[ni] = oi

        new_states: List[RawBoneInitialState] = []
        for ni in range(new_bone_count):
            if ni in new_to_old:
                new_states.append(self.initial_states[new_to_old[ni]])
            else:
                new_states.append(new_bone_pose_fn(ni, self.is_additive))
        self.initial_states = new_states
        self.bone_count = new_bone_count

        new_entries: List[Tuple[int, Optional[int], Optional[int], bytearray]] = []
        for typ, sub, bone, raw in self.entries:
            if bone is None:  # type=0, subtype=2 sound event
                new_entries.append((typ, sub, None, raw))
                continue
            if not (0 <= bone < len(old_to_new)):
                raise ValueError(f"Animation keyframe bone index {bone} out of old range [0, {len(old_to_new)})")
            nb = old_to_new[bone]
            if nb is None:
                # Bone was removed in new skeleton: drop keyframe
                continue
            buf = bytearray(raw)
            if typ == 0:
                struct.pack_into("<I", buf, 2, nb)
            else:
                buf[0] = (buf[0] & 0x0F) | ((nb & 0x0F) << 4)
                buf[1] = (buf[1] & 0xC0) | ((nb >> 4) & 0x3F)
            new_entries.append((typ, sub, nb, buf))
        self.entries = new_entries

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
