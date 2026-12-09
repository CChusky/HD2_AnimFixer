"""Game data discovery, cached vanilla skeleton/SM/animation index, history snapshots, and bone alignment."""

from __future__ import annotations

import json
import math
import os
import re
import struct
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .i18n import tr
from .stingray import (
    ANIM_TYPE,
    BONES_TYPE,
    PATCH_MAGIC,
    SM_TYPE,
    UNIT_TYPE,
    AnimationAsset,
    BonesData,
    SlimArchiveReader,
    StateMachineAsset,
    UnitHeaderInfo,
    UnitTocFile,
    extract_sm_animation_ids,
    murmur32_hash,
)


def _resolve_tool_dirs() -> Tuple[Path, Path]:
    """Return (shipped_root, writable_runtime_root)."""
    if getattr(sys, "frozen", False):
        shipped = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "HD2_AnimFixer"
        return shipped, base
    repo_root = Path(__file__).resolve().parent.parent
    # Use repo_root if writable, otherwise user data dir (e.g. pip-installed into read-only site-packages)
    if (repo_root / "snapshots").is_dir() and os.access(repo_root, os.W_OK):
        return repo_root, repo_root
    pkg_dir = Path(__file__).resolve().parent
    shipped = repo_root if (repo_root / "snapshots").is_dir() else pkg_dir
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".cache")) / "HD2_AnimFixer"
    return shipped, base


SHIPPED_ROOT, TOOL_ROOT = _resolve_tool_dirs()
CACHE_DIR = TOOL_ROOT / "cache"
SNAPSHOT_PATH = TOOL_ROOT / "snapshots" / "bones_history.json"
SHIPPED_SNAPSHOT_PATH = SHIPPED_ROOT / "snapshots" / "bones_history.json"


def _read_registry_steam_paths() -> List[Path]:
    paths: List[Path] = []
    if os.name != "nt":
        return paths
    try:
        import winreg

        for root_key, subkey, val_name in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        ):
            try:
                with winreg.OpenKey(root_key, subkey) as k:
                    v, _ = winreg.QueryValueEx(k, val_name)
                    if v:
                        paths.append(Path(v))
            except OSError:
                pass
    except Exception:
        pass
    return paths


def find_game_data_dir(explicit: Optional[Path] = None) -> Optional[Path]:
    """Locate Helldivers 2 `data` folder across Steam libraries or common paths."""
    if explicit:
        p = Path(explicit)
        if (p / "data").is_dir() and ((p / "data" / "bundles.nxa").exists() or (p / "data" / "9ba626afa44a3aa3").exists()):
            return p / "data"
        if p.is_dir() and ((p / "bundles.nxa").exists() or (p / "9ba626afa44a3aa3").exists()):
            return p

    steam_roots = _read_registry_steam_paths() + [
        Path(r"C:\Program Files (x86)\Steam"),
        Path(r"C:\Program Files\Steam"),
        Path(r"D:\Steam"),
        Path(r"D:\SteamLibrary"),
        Path(r"E:\SteamLibrary"),
        Path(r"F:\SteamLibrary"),
    ]
    lib_dirs: List[Path] = []
    seen = set()
    for sr in steam_roots:
        if not sr.exists():
            continue
        if sr not in seen:
            seen.add(sr)
            lib_dirs.append(sr)
        vdf = sr / "steamapps" / "libraryfolders.vdf"
        if not vdf.exists():
            vdf = sr / "config" / "libraryfolders.vdf"
        if vdf.exists():
            try:
                txt = vdf.read_text(encoding="utf-8", errors="ignore")
                for m in re.finditer(r'"path"\s+"([^"]+)"', txt):
                    lp = Path(m.group(1).replace("\\\\", "\\"))
                    if lp.exists() and lp not in seen:
                        seen.add(lp)
                        lib_dirs.append(lp)
            except OSError:
                pass

    for ld in lib_dirs:
        cand = ld / "steamapps" / "common" / "Helldivers 2" / "data"
        if cand.is_dir() and ((cand / "bundles.nxa").exists() or (cand / "9ba626afa44a3aa3").exists()):
            return cand
    return None


def _game_signature(data_dir: Path) -> str:
    parts = []
    for rel in ("bundle_database.data", "bundles.nxa", "9ba626afa44a3aa3", "../bin/helldivers2.exe"):
        p = (data_dir / rel).resolve()
        if p.exists():
            st = p.stat()
            parts.append(f"{p.name}:{st.st_size}:{int(st.st_mtime)}")
    return "_".join(parts) or "unknown"


class GameIndex:
    """Indexed view of current vanilla game skeletons, units, state machines, and animation links."""

    def __init__(
        self,
        data_dir: Path,
        progress_cb: Optional[Callable[[str], None]] = None,
        force_rebuild: bool = False,
        lang: Optional[str] = None,
    ):
        self.data_dir = Path(data_dir)
        self.lang = lang
        self.reader = SlimArchiveReader(self.data_dir)
        self.sig = _game_signature(self.data_dir)
        self.bones: Dict[str, Dict] = {}
        self.anim_to_bones: Dict[str, List[str]] = {}
        self.sm_to_bones: Dict[str, List[str]] = {}
        self.bones_to_unit: Dict[str, str] = {}
        self.locs: Dict[str, Dict[str, Tuple[str, int, int]]] = {
            "bones": {},
            "unit": {},
            "sm": {},
            "anim": {},
        }
        self._rest_cache: Dict[str, Dict[int, Tuple[List[float], List[float], List[float]]]] = {}
        self._unit_cache: Dict[str, UnitTocFile] = {}
        self._load_or_build(progress_cb, force_rebuild=force_rebuild)

    def close(self) -> None:
        self.reader.close()

    def __enter__(self) -> "GameIndex":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _cache_file(self) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", self.sig)[:80]
        return CACHE_DIR / f"game_index_{safe}.json"

    def _load_or_build(self, progress_cb: Optional[Callable[[str], None]], force_rebuild: bool) -> None:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cpath = self._cache_file()
        if not force_rebuild and cpath.exists():
            try:
                doc = json.loads(cpath.read_text(encoding="utf-8"))
                if doc.get("signature") == self.sig:
                    self.bones = doc["bones"]
                    self.anim_to_bones = doc["anim_to_bones"]
                    self.sm_to_bones = doc["sm_to_bones"]
                    self.bones_to_unit = doc["bones_to_unit"]
                    self.locs = doc["locs"]
                    return
            except Exception:
                pass

        if progress_cb:
            progress_cb(tr("idx.scanning", lang=self.lang))

        t0 = time.perf_counter()
        pkg_assets: Dict[str, List[Tuple[int, int, int, int]]] = {}
        for pkg in self.reader.iter_package_names():
            toc = self.reader.read_package_toc(pkg)
            if not toc or len(toc) < 72:
                continue
            mg, nt, nf = struct.unpack_from("<III", toc, 0)
            if mg != PATCH_MAGIC:
                continue
            off0 = 72 + 32 * nt
            if off0 + 80 * nf > len(toc):
                continue
            for i in range(nf):
                fid, tid, st = struct.unpack_from("<QQQ", toc, off0 + 80 * i)
                sz = struct.unpack_from("<I", toc, off0 + 80 * i + 56)[0]
                hx = f"{fid:016x}"
                if tid == BONES_TYPE:
                    if hx not in self.locs["bones"]:
                        self.locs["bones"][hx] = [pkg, st, sz]
                        pkg_assets.setdefault(pkg, []).append((tid, fid, st, sz))
                elif tid == UNIT_TYPE:
                    if hx not in self.locs["unit"]:
                        self.locs["unit"][hx] = [pkg, st, sz]
                        pkg_assets.setdefault(pkg, []).append((tid, fid, st, sz))
                elif tid == SM_TYPE:
                    if hx not in self.locs["sm"]:
                        self.locs["sm"][hx] = [pkg, st, sz]
                        pkg_assets.setdefault(pkg, []).append((tid, fid, st, sz))
                elif tid == ANIM_TYPE:
                    if hx not in self.locs["anim"]:
                        self.locs["anim"][hx] = [pkg, st, sz]

        # Extract all .bones, .state_machine, and first 0x38 bytes of .unit by package
        sm_anims: Dict[str, List[int]] = {}
        sm_to_bset: Dict[str, set] = {}
        for pkg, items in pkg_assets.items():
            # For UNIT we only need first 0x38 bytes here!
            ranges = []
            req_map = []
            for tid, fid, st, sz in items:
                rsz = min(sz, 0x38) if tid == UNIT_TYPE else sz
                ranges.append((st, rsz))
                req_map.append((tid, fid, (st, rsz)))
            blobs = self.reader.read_package_range(pkg, ranges)
            for tid, fid, key in req_map:
                blob = blobs.get(key, b"")
                hx = f"{fid:016x}"
                if tid == BONES_TYPE and blob:
                    try:
                        b = BonesData.from_bytes(blob)
                        self.bones[hx] = {
                            "names": b.bone_names,
                            "hashes": b.bone_hashes,
                            "lods": b.lod_counts,
                        }
                    except Exception:
                        pass
                elif tid == UNIT_TYPE and len(blob) >= 0x38:
                    bref, = struct.unpack_from("<Q", blob, 0x08)
                    sref, = struct.unpack_from("<Q", blob, 0x20)
                    if bref:
                        bhx = f"{bref:016x}"
                        self.bones_to_unit.setdefault(bhx, hx)
                        if sref:
                            sm_to_bset.setdefault(f"{sref:016x}", set()).add(bhx)
                elif tid == SM_TYPE and blob:
                    aids = extract_sm_animation_ids(blob)
                    if aids:
                        sm_anims[hx] = aids

        self.sm_to_bones = {k: sorted(v) for k, v in sm_to_bset.items()}
        anim_bmap: Dict[str, set] = {}
        for sm_hx, aids in sm_anims.items():
            bset = sm_to_bset.get(sm_hx)
            if not bset:
                continue
            for aid in aids:
                anim_bmap.setdefault(f"{aid:016x}", set()).update(bset)
        self.anim_to_bones = {k: sorted(v) for k, v in anim_bmap.items()}

        dt = time.perf_counter() - t0
        if progress_cb:
            progress_cb(
                tr(
                    "idx.done",
                    lang=self.lang,
                    dt=dt,
                    bones=len(self.bones),
                    sms=len(self.locs["sm"]),
                    anims=len(self.anim_to_bones),
                )
            )

        doc = {
            "signature": self.sig,
            "bones": self.bones,
            "anim_to_bones": self.anim_to_bones,
            "sm_to_bones": self.sm_to_bones,
            "bones_to_unit": self.bones_to_unit,
            "locs": self.locs,
        }
        cpath.write_text(json.dumps(doc), encoding="utf-8")

    def get_bones(self, bones_id_hex: str) -> Optional[BonesData]:
        entry = self.bones.get(bones_id_hex)
        if not entry:
            return None
        return BonesData(entry["hashes"], entry["names"], entry["lods"], [0.0] * len(entry["lods"]))

    def get_asset_bytes(self, kind_key: str, fid_hex: str) -> Optional[bytes]:
        loc = self.locs.get(kind_key, {}).get(fid_hex)
        if not loc:
            return None
        pkg, st, sz = loc
        return self.reader.read_package_range(pkg, [(st, sz)]).get((st, sz))

    def get_vanilla_animation(self, anim_id_hex: str) -> Optional[AnimationAsset]:
        blob = self.get_asset_bytes("anim", anim_id_hex)
        if not blob:
            return None
        return AnimationAsset.from_bytes(blob)

    def get_vanilla_sm(self, sm_id_hex: str) -> Optional[StateMachineAsset]:
        blob = self.get_asset_bytes("sm", sm_id_hex)
        if not blob:
            return None
        return StateMachineAsset(blob)

    def get_vanilla_unit(self, unit_id_hex: str) -> Optional[UnitTocFile]:
        cached = self._unit_cache.get(unit_id_hex)
        if cached is not None:
            return cached
        blob = self.get_asset_bytes("unit", unit_id_hex)
        if not blob:
            return None
        u = UnitTocFile.from_bytes(blob)
        self._unit_cache[unit_id_hex] = u
        return u

    def get_unit_rest_poses(self, bones_id_hex: str) -> Dict[int, Tuple[List[float], List[float], List[float]]]:
        if bones_id_hex in self._rest_cache:
            return self._rest_cache[bones_id_hex]
        # Prefer unit whose ID == bones_id_hex first (e.g. cha_avatar 4d1c334d294dfa97), else recorded user unit
        unit_hex = bones_id_hex if bones_id_hex in self.locs["unit"] else self.bones_to_unit.get(bones_id_hex)
        rest: Dict[int, Tuple[List[float], List[float], List[float]]] = {}
        if unit_hex:
            blob = self.get_asset_bytes("unit", unit_hex)
            if blob:
                u = UnitHeaderInfo.from_bytes(blob, with_transforms=True)
                rest = u.rest_by_hash
        self._rest_cache[bones_id_hex] = rest
        return rest


class BoneSnapshotStore:
    """Manages historical .bones snapshots so past skeleton layouts are preserved across game updates."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path is not None else SNAPSHOT_PATH
        self.data: Dict = {"version": 1, "skeletons": {}}
        # Load user snapshot file if present; otherwise seed from shipped seed snapshot (only when using default store)
        src = self.path if self.path.exists() else (SHIPPED_SNAPSHOT_PATH if path is None and SHIPPED_SNAPSHOT_PATH.exists() else None)
        if src is not None:
            try:
                self.data = json.loads(src.read_text(encoding="utf-8"))
            except Exception:
                self.data = {"version": 1, "skeletons": {}}
        # Backfill shipped overrides/variants if user's runtime cache predates a tool upgrade
        if path is None and src == self.path and SHIPPED_SNAPSHOT_PATH.exists() and SHIPPED_SNAPSHOT_PATH != self.path:
            try:
                shipped = json.loads(SHIPPED_SNAPSHOT_PATH.read_text(encoding="utf-8"))
                self._merge_shipped_defaults(shipped)
            except Exception:
                pass

    def _merge_shipped_defaults(self, shipped: Dict) -> None:
        skels = self.data.setdefault("skeletons", {})
        for bhx, cnt_map in shipped.get("skeletons", {}).items():
            dst_cnt_map = skels.setdefault(bhx, {})
            for cnt_str, items in cnt_map.items():
                dst_items: List[Dict] = dst_cnt_map.setdefault(cnt_str, [])
                for s_item in items:
                    matched = None
                    for d_item in dst_items:
                        if d_item.get("names") == s_item.get("names") and d_item.get("hashes") == s_item.get("hashes"):
                            matched = d_item
                            break
                    if matched is None:
                        dst_items.append(s_item)
                    elif "unit_node_overrides" in s_item and "unit_node_overrides" not in matched:
                        matched["unit_node_overrides"] = s_item["unit_node_overrides"]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), encoding="utf-8")

    def add_bones_record(self, bones_id_hex: str, names: List[str], hashes: Optional[List[int]] = None, tag: str = "") -> bool:
        if hashes is None:
            hashes = [murmur32_hash(n) for n in names]
        skel_map = self.data.setdefault("skeletons", {}).setdefault(bones_id_hex, {})
        cnt_key = str(len(names))
        variants: List[Dict] = skel_map.setdefault(cnt_key, [])
        for v in variants:
            if v.get("names") == names and v.get("hashes") == hashes:
                return False
        variants.append({"names": names, "hashes": hashes, "tag": tag})
        return True

    def find_variants(self, bones_id_hex: str, bone_count: int) -> List[BonesData]:
        skel_map = self.data.get("skeletons", {}).get(bones_id_hex, {})
        raw_list = skel_map.get(str(bone_count), [])
        out: List[BonesData] = []
        for item in raw_list:
            out.append(BonesData(item["hashes"], item["names"], [len(item["names"])], [0.0]))
        return out

    def find_reverse_target_variants(self, bones_id_hex: str, current_count: int) -> List[BonesData]:
        """Return historical snapshot variants matching a different bone count (legacy smaller counts first)."""
        skel_map = self.data.get("skeletons", {}).get(bones_id_hex, {})
        smaller: List[Tuple[int, Dict]] = []
        larger: List[Tuple[int, Dict]] = []
        for cnt_str, items in skel_map.items():
            if not cnt_str.isdigit():
                continue
            cnt = int(cnt_str)
            if cnt == current_count:
                continue
            target_list = smaller if cnt < current_count else larger
            for item in items:
                target_list.append((cnt, item))
        smaller.sort(key=lambda pair: -pair[0])
        larger.sort(key=lambda pair: pair[0])
        out: List[BonesData] = []
        for _, item in smaller + larger:
            out.append(BonesData(item["hashes"], item["names"], [len(item["names"])], [0.0]))
        return out

    def find_unit_node_overrides(
        self, bones_id_hex: str, bone_count: int
    ) -> Dict[int, Tuple[Tuple[float, ...], Tuple[float, ...]]]:
        """Return optional stored unit node (local_transform_16f, world_mat_16f) overrides keyed by name_hash."""
        skel_map = self.data.get("skeletons", {}).get(bones_id_hex, {})
        out: Dict[int, Tuple[Tuple[float, ...], Tuple[float, ...]]] = {}
        for item in skel_map.get(str(bone_count), []):
            raw_ov = item.get("unit_node_overrides")
            if not isinstance(raw_ov, dict):
                continue
            for h_hex, vals in raw_ov.items():
                lt16 = vals.get("lt16")
                mat16 = vals.get("mat16")
                if isinstance(lt16, list) and len(lt16) == 16 and isinstance(mat16, list) and len(mat16) == 16:
                    out[int(h_hex, 16)] = (tuple(float(x) for x in lt16), tuple(float(x) for x in mat16))
            if out:
                break
        return out

    def list_all_variants(self, bones_id_hex: str) -> List[BonesData]:
        skel_map = self.data.get("skeletons", {}).get(bones_id_hex, {})
        out: List[BonesData] = []
        for cnt_str in sorted(skel_map.keys(), key=lambda x: int(x) if x.isdigit() else 0):
            for item in skel_map.get(cnt_str, []):
                out.append(BonesData(item["hashes"], item["names"], [len(item["names"])], [0.0]))
        return out

    def snapshot_from_game(self, game_index: GameIndex, tag: str = "") -> Tuple[int, int]:
        added = 0
        total = 0
        for bhx, entry in game_index.bones.items():
            total += 1
            if self.add_bones_record(bhx, entry["names"], entry["hashes"], tag=tag or game_index.sig):
                added += 1
        self.save()
        return added, total


def _pdist(a: Sequence[float], b: Sequence[float]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _rdist(q1: Sequence[float], q2: Sequence[float]) -> float:
    d1 = sum((x - y) ** 2 for x, y in zip(q1, q2)) ** 0.5
    d2 = sum((x + y) ** 2 for x, y in zip(q1, q2)) ** 0.5
    return min(d1, d2)


def _hungarian_min_cost(cost: List[List[float]]) -> List[int]:
    """O(n^3) Hungarian algorithm for rectangular cost[row][col] (rows <= cols). Returns col for each row."""
    n = len(cost)
    m = len(cost[0]) if n else 0
    if n == 0:
        return []
    INF = 1e18
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [INF] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = INF
            j1 = 0
            row = cost[i0 - 1]
            for j in range(1, m + 1):
                if not used[j]:
                    cur = row[j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    ans = [-1] * n
    for j in range(1, m + 1):
        if p[j] > 0:
            ans[p[j] - 1] = j - 1
    return ans


def infer_bone_mapping_from_vanilla(
    anim_pairs: Sequence[Tuple[AnimationAsset, AnimationAsset]],
    old_count: int,
    new_count: int,
) -> Tuple[List[Optional[int]], float, float]:
    """Infer old_idx -> new_idx mapping from initial_bone_states when historical .bones is missing.

    Returns (old_to_new, matched_fraction, median_pos_error).
    """
    decoded_pairs = [
        ([s.decode_pose() for s in ma.initial_states], [s.decode_pose() for s in va.initial_states])
        for ma, va in anim_pairs
    ]
    # Build cost matrix (old_count x new_count)
    # Note: if old_count > new_count (bones removed), pad Hungarian cols or transpose cleanly
    swap_dims = old_count > new_count
    rows = old_count if not swap_dims else new_count
    cols = new_count if not swap_dims else old_count
    cost = [[0.0] * cols for _ in range(rows)]
    for oi in range(old_count):
        for ni in range(new_count):
            tot = 0.0
            for md, vd in decoded_pairs:
                mp, mr, ms = md[oi]
                vp, vr, vs = vd[ni]
                pd = _pdist(mp, vp)
                rd = _rdist(mr, vr)
                sd = _pdist(ms, vs)
                tot += pd + 0.08 * rd + 0.5 * sd
            avg = tot / len(decoded_pairs)
            if not swap_dims:
                cost[oi][ni] = avg
            else:
                cost[ni][oi] = avg

    assign = _hungarian_min_cost(cost)
    old_to_new: List[Optional[int]] = [None] * old_count
    pos_errs: List[float] = []
    if not swap_dims:
        for oi, ni in enumerate(assign):
            old_to_new[oi] = ni
            min_pd = min(_pdist(md[oi][0], vd[ni][0]) for md, vd in decoded_pairs)
            pos_errs.append(min_pd)
    else:
        for ni, oi in enumerate(assign):
            old_to_new[oi] = ni
            min_pd = min(_pdist(md[oi][0], vd[ni][0]) for md, vd in decoded_pairs)
            pos_errs.append(min_pd)

    pos_errs.sort()
    exact_cnt = sum(1 for e in pos_errs if e < 0.01)
    med = pos_errs[len(pos_errs) // 2] if pos_errs else 0.0
    return old_to_new, exact_cnt / max(1, len(pos_errs)), med
