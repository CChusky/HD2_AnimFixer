"""Universal scanner and repair engine for Helldivers 2 mod animation & skeleton mismatches."""

from __future__ import annotations

import os
import re
import shutil
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .game_index import (
    TOOL_ROOT,
    BoneSnapshotStore,
    GameIndex,
    infer_bone_mapping_from_vanilla,
)
from .i18n import tr
from .stingray import (
    ANIM_TYPE,
    BONES_TYPE,
    CHA_AVATAR_ID_HEX,
    PATCH_MAGIC,
    SM_TYPE,
    UNIT_TYPE,
    AnimationAsset,
    BonesData,
    PatchArchive,
    RawBoneInitialState,
    StateMachineAsset,
    UnitHeaderInfo,
    UnitTocFile,
)

PATCH_NAME_RE = re.compile(r"^[0-9a-f]{16}\.patch_\d+$", re.IGNORECASE)
IGNORED_DIR_PARTS = {"_backup_before_animfix", "__pycache__"}


@dataclass
class PatchFixReport:
    source_label: str
    status: str  # "OK", "NEEDS_FIX", "FIXED", "WARNING", "ERROR"
    total_anims: int = 0
    fixed_anims: int = 0
    fixed_sms: int = 0
    total_units: int = 0
    fixed_units: int = 0
    fixed_origins: int = 0
    details: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    backup_path: Optional[str] = None
    output_path: Optional[str] = None


def is_patch_main_file(path: Path) -> bool:
    return path.is_file() and bool(PATCH_NAME_RE.match(path.name))


def discover_inputs(inputs: Sequence[Path]) -> List[Tuple[str, Path]]:
    """Expand files, folders, and .zip archives into ('patch'|'zip', Path) items."""
    out: List[Tuple[str, Path]] = []
    seen = set()
    for raw in inputs:
        p = Path(raw).resolve()
        if not p.exists():
            continue
        if p.is_file():
            if p.suffix.lower() == ".zip":
                key = ("zip", p)
                if key not in seen:
                    seen.add(key)
                    out.append(key)
            elif is_patch_main_file(p):
                key = ("patch", p)
                if key not in seen:
                    seen.add(key)
                    out.append(key)
        elif p.is_dir():
            for root, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if d not in IGNORED_DIR_PARTS and not d.startswith(".")]
                for fn in sorted(files):
                    fp = Path(root) / fn
                    if PATCH_NAME_RE.match(fn):
                        key = ("patch", fp.resolve())
                        if key not in seen:
                            seen.add(key)
                            out.append(key)
    return out


def _map_by_hashes_and_names(old_b: BonesData, new_b: BonesData) -> Tuple[List[Optional[int]], int, int]:
    """Compute old_idx -> new_idx using BoneHash first and BoneName fallback."""
    new_by_hash: Dict[int, List[int]] = {}
    for ni, h in enumerate(new_b.bone_hashes):
        new_by_hash.setdefault(h, []).append(ni)
    new_by_name: Dict[str, int] = {name: ni for ni, name in enumerate(new_b.bone_names)}

    old_to_new: List[Optional[int]] = [None] * old_b.num_bones
    matched = 0
    removed = 0
    for oi, (oh, oname) in enumerate(zip(old_b.bone_hashes, old_b.bone_names)):
        ni = new_by_name.get(oname)
        if ni is None:
            cands = new_by_hash.get(oh, ())
            if len(cands) == 1:
                ni = cands[0]
        if ni is not None:
            old_to_new[oi] = ni
            matched += 1
        else:
            removed += 1
    return old_to_new, matched, removed


def _choose_best_snapshot(
    variants: List[BonesData],
    new_b: BonesData,
    anim_pairs: Sequence[Tuple[AnimationAsset, AnimationAsset]],
) -> Tuple[BonesData, List[Optional[int]]]:
    if len(variants) == 1 or not anim_pairs:
        v = variants[0]
        m, _, _ = _map_by_hashes_and_names(v, new_b)
        return v, m

    best_score = 1e18
    best_v = variants[0]
    best_map, _, _ = _map_by_hashes_and_names(best_v, new_b)
    for cand in variants:
        mp, _, _ = _map_by_hashes_and_names(cand, new_b)
        tot = 0.0
        cnt = 0
        for oi, ni in enumerate(mp):
            if ni is None:
                continue
            for ma, va in anim_pairs:
                mp_pos = ma.initial_states[oi].decode_pose()[0]
                vp_pos = va.initial_states[ni].decode_pose()[0]
                d = sum((a - b) ** 2 for a, b in zip(mp_pos, vp_pos)) ** 0.5
                tot += d
                cnt += 1
        avg = tot / max(1, cnt)
        if avg < best_score:
            best_score = avg
            best_v = cand
            best_map = mp
    return best_v, best_map


def _resolve_reverse_target(
    bhx: str,
    vb: BonesData,
    snapshots: BoneSnapshotStore,
    old_bones_override: Optional[BonesData],
) -> Optional[Tuple[BonesData, str, List[Optional[int]], int, int]]:
    """Resolve historical target skeleton for reverse downgrade (current vb -> target legacy skeleton)."""
    if old_bones_override is not None and old_bones_override.num_bones != vb.num_bones:
        mp, matched, removed = _map_by_hashes_and_names(vb, old_bones_override)
        min_req = max(1, int(0.70 * min(vb.num_bones, old_bones_override.num_bones)))
        if matched >= min_req:
            return old_bones_override, "override", mp, matched, removed

    variants = snapshots.find_reverse_target_variants(bhx, vb.num_bones)
    if not variants:
        return None
    best = None
    best_score = (-1, -1, -1)
    for cand in variants:
        mp, matched, removed = _map_by_hashes_and_names(vb, cand)
        is_smaller = 1 if cand.num_bones < vb.num_bones else 0
        score = (is_smaller, matched, -abs(vb.num_bones - cand.num_bones))
        if score > best_score:
            best_score = score
            best = (cand, "snapshot", mp, matched, removed)
    return best


def process_patch_bytes(
    raw_bytes: bytes,
    source_label: str,
    game_index: GameIndex,
    snapshots: BoneSnapshotStore,
    *,
    dry_run: bool = False,
    old_bones_override: Optional[BonesData] = None,
    force_custom_bones: bool = False,
    allow_low_confidence: bool = False,
    fix_units: bool = True,
    fix_origins: bool = True,
    fix_anims: bool = True,
    reverse: bool = False,
    lang: Optional[str] = None,
) -> Tuple[PatchFixReport, Optional[bytes]]:
    """Inspect or repair an in-memory .patch_* buffer (without companion .gpu_resources)."""
    rep, out_patch, _ = process_patch_bundle(
        raw_bytes,
        source_label,
        game_index,
        snapshots,
        gpu_bytes=None,
        dry_run=dry_run,
        old_bones_override=old_bones_override,
        force_custom_bones=force_custom_bones,
        allow_low_confidence=allow_low_confidence,
        fix_units=fix_units,
        fix_origins=fix_origins,
        fix_anims=fix_anims,
        reverse=reverse,
        lang=lang,
    )
    return rep, out_patch


def process_patch_bundle(
    raw_bytes: bytes,
    source_label: str,
    game_index: GameIndex,
    snapshots: BoneSnapshotStore,
    *,
    gpu_bytes: Optional[bytes] = None,
    dry_run: bool = False,
    old_bones_override: Optional[BonesData] = None,
    force_custom_bones: bool = False,
    allow_low_confidence: bool = False,
    fix_units: bool = True,
    fix_origins: bool = True,
    fix_anims: bool = True,
    reverse: bool = False,
    lang: Optional[str] = None,
) -> Tuple[PatchFixReport, Optional[bytes], Optional[bytes]]:
    """Inspect or repair an in-memory .patch_* + optional .gpu_resources bundle."""
    report = PatchFixReport(source_label=source_label, status="OK")
    try:
        patch = PatchArchive.from_bytes(raw_bytes)
    except Exception as exc:
        report.status = "ERROR"
        report.warnings.append(tr("fix.bad_patch", lang=lang, err=exc))
        return report, None, None

    # Gather local assets inside the patch first
    local_bones: Dict[str, BonesData] = {}
    local_sm_to_bones: Dict[str, set] = {}
    local_anim_to_bones: Dict[str, set] = {}
    anim_recs = []
    sm_recs = []
    unit_recs = []

    for rec in patch.records:
        hx = f"{rec.file_id:016x}"
        if rec.type_id == BONES_TYPE and rec.payload:
            try:
                local_bones[hx] = BonesData.from_bytes(rec.payload)
            except Exception:
                pass
        elif rec.type_id == UNIT_TYPE and len(rec.payload) >= 0x38:
            unit_recs.append(rec)
            try:
                uh = UnitHeaderInfo.from_bytes(rec.payload, with_transforms=False)
                if uh.bones_ref and uh.sm_ref:
                    local_sm_to_bones.setdefault(f"{uh.sm_ref:016x}", set()).add(f"{uh.bones_ref:016x}")
            except Exception:
                pass
        elif rec.type_id == SM_TYPE and rec.payload:
            sm_recs.append(rec)
            try:
                sm_obj = StateMachineAsset(rec.payload)
                brefs = local_sm_to_bones.get(hx) or set(game_index.sm_to_bones.get(hx, []))
                for aid in sm_obj.animation_ids:
                    local_anim_to_bones.setdefault(f"{aid:016x}", set()).update(brefs)
            except Exception:
                pass
        elif rec.type_id == ANIM_TYPE and rec.payload:
            anim_recs.append(rec)

    report.total_anims = len(anim_recs)
    report.total_units = len(unit_recs)
    skipped_anim_assets = 0
    if not fix_anims:
        skipped_anim_assets = len(anim_recs) + len(sm_recs)
        if skipped_anim_assets:
            report.warnings.append(tr("fix.anims_skipped_by_flag", lang=lang, count=skipped_anim_assets))
        anim_recs = []
        sm_recs = []
    if not anim_recs and not sm_recs and not unit_recs:
        if skipped_anim_assets:
            report.status = "WARNING"
            return report, None, None
        report.details.append(tr("fix.no_anim_or_sm", lang=lang))
        return report, None, None

    # Parse animations and detect (bones_id_hex, old_count) mismatches
    parsed_anims: List[Tuple[object, AnimationAsset, Optional[str], Optional[BonesData]]] = []
    groups: Dict[Tuple[str, int], List[Tuple[object, AnimationAsset]]] = {}
    unresolved_anims: List[str] = []

    for rec in anim_recs:
        hx = f"{rec.file_id:016x}"
        try:
            anim = AnimationAsset.from_bytes(rec.payload)
        except Exception as exc:
            report.warnings.append(tr("fix.bad_anim", lang=lang, id=hx, err=exc))
            continue

        cands = list(game_index.anim_to_bones.get(hx, []))
        for b in local_anim_to_bones.get(hx, ()):
            if b not in cands:
                cands.append(b)

        if not cands:
            unresolved_anims.append(f"{hx} (bones={anim.bone_count})")
            parsed_anims.append((rec, anim, None, None))
            continue

        # Pick skeleton candidate suited to conversion direction
        chosen_bhx = None
        chosen_van_bones = None
        if reverse:
            for bhx in cands:
                vb = game_index.get_bones(bhx)
                if vb is not None:
                    if vb.num_bones == anim.bone_count and _resolve_reverse_target(bhx, vb, snapshots, old_bones_override) is not None:
                        chosen_bhx = bhx
                        chosen_van_bones = vb
                        break
                    if chosen_bhx is None:
                        chosen_bhx = bhx
                        chosen_van_bones = vb
            parsed_anims.append((rec, anim, chosen_bhx, chosen_van_bones))
            if (
                chosen_bhx
                and chosen_van_bones
                and anim.bone_count == chosen_van_bones.num_bones
                and _resolve_reverse_target(chosen_bhx, chosen_van_bones, snapshots, old_bones_override) is not None
            ):
                groups.setdefault((chosen_bhx, anim.bone_count), []).append((rec, anim))
        else:
            for bhx in cands:
                vb = game_index.get_bones(bhx)
                if vb is not None:
                    if vb.num_bones != anim.bone_count:
                        chosen_bhx = bhx
                        chosen_van_bones = vb
                        break
                    if chosen_bhx is None:
                        chosen_bhx = bhx
                        chosen_van_bones = vb

            parsed_anims.append((rec, anim, chosen_bhx, chosen_van_bones))
            if chosen_bhx and chosen_van_bones and anim.bone_count != chosen_van_bones.num_bones:
                groups.setdefault((chosen_bhx, anim.bone_count), []).append((rec, anim))

    if unresolved_anims:
        report.warnings.append(
            tr("fix.unresolved_anims", lang=lang, count=len(unresolved_anims), sample=", ".join(unresolved_anims[:5]))
        )

    # Check StateMachines for mismatched BlendMasks, Ragdolls, or stale HKIK (unk02) chains
    parsed_sms: List[Tuple[object, StateMachineAsset, Optional[str], Optional[BonesData]]] = []
    stale_ik_sms: List[Tuple[object, StateMachineAsset, str, BonesData, List[Optional[int]]]] = []
    for rec in sm_recs:
        hx = f"{rec.file_id:016x}"
        try:
            sm_obj = StateMachineAsset(rec.payload)
        except Exception as exc:
            report.warnings.append(tr("fix.bad_sm", lang=lang, id=hx, err=exc))
            continue
        b_cands = list(game_index.sm_to_bones.get(hx, [])) + list(local_sm_to_bones.get(hx, ()))
        b_cands = list(dict.fromkeys(b_cands))
        for bhx in b_cands:
            vb = game_index.get_bones(bhx)
            if not vb:
                continue
            bm_counts = {len(w) for w in sm_obj.blend_masks if len(w) > 0}
            if reverse:
                rev_tgt = _resolve_reverse_target(bhx, vb, snapshots, old_bones_override)
                if rev_tgt is None:
                    continue
                target_b, _, van_to_old, _, _ = rev_tgt
                if vb.num_bones in bm_counts:
                    parsed_sms.append((rec, sm_obj, bhx, vb))
                    if (bhx, vb.num_bones) not in groups:
                        groups[(bhx, vb.num_bones)] = []
                    break
                if (not bm_counts) and (sm_obj.ragdolls or sm_obj.unk02_blob) and any(k[0] == bhx for k in groups):
                    parsed_sms.append((rec, sm_obj, bhx, vb))
                    break
                if sm_obj.unk02_blob:
                    if bhx in local_bones and local_bones[bhx].num_bones == vb.num_bones and not force_custom_bones:
                        continue
                    van_sm = game_index.get_vanilla_sm(hx)
                    if sm_obj.needs_reverse_ik_repair(van_sm, van_to_old):
                        stale_ik_sms.append((rec, sm_obj, bhx, target_b, van_to_old))
                        report.details.append(
                            tr("fix.sm_ik_detail", lang=lang, sm_id=hx, old_cnt=vb.num_bones, new_cnt=target_b.num_bones)
                        )
                        break
            else:
                mismatched = [cnt for cnt in bm_counts if cnt != vb.num_bones]
                if mismatched:
                    parsed_sms.append((rec, sm_obj, bhx, vb))
                    for cnt in mismatched:
                        if (bhx, cnt) not in groups:
                            groups[(bhx, cnt)] = []
                    break
                if (not bm_counts) and (sm_obj.ragdolls or sm_obj.unk02_blob) and any(k[0] == bhx for k in groups):
                    parsed_sms.append((rec, sm_obj, bhx, vb))
                    break
                # Recover partially-patched SMs (e.g. from older fixer runs before HKIK support)
                if sm_obj.unk02_blob:
                    if bhx in local_bones and local_bones[bhx].num_bones != vb.num_bones and not force_custom_bones:
                        continue
                    van_sm = game_index.get_vanilla_sm(hx)
                    if van_sm is not None:
                        cand_variants: List[BonesData] = []
                        if old_bones_override is not None and old_bones_override.num_bones != vb.num_bones:
                            cand_variants.append(old_bones_override)
                        for v in snapshots.list_all_variants(bhx):
                            if v.num_bones != vb.num_bones:
                                cand_variants.append(v)
                        cand_maps = [
                            (cv.num_bones, _map_by_hashes_and_names(cv, vb)[0])
                            for cv in cand_variants
                        ]
                        ik_hit = sm_obj.needs_ik_repair(van_sm, cand_maps)
                        if ik_hit is not None:
                            old_cnt, ik_map = ik_hit
                            stale_ik_sms.append((rec, sm_obj, bhx, vb, ik_map))
                            report.details.append(
                                tr("fix.sm_ik_detail", lang=lang, sm_id=hx, old_cnt=old_cnt, new_cnt=vb.num_bones)
                            )
                            break

    # Inspect .unit assets for embedded 55 skeleton (cha_avatar) migration/downgrade and vanilla origin mismatches
    target_cha: Optional[UnitTocFile] = game_index.get_vanilla_unit(CHA_AVATAR_ID_HEX) if (fix_units and unit_recs) else None

    # --- Make silent skips loud: these are the usual causes of "the fixer says nothing to fix" reports ---
    if unit_recs and not fix_units and not reverse:
        report.warnings.append(tr("fix.units_skipped_by_flag", lang=lang, count=len(unit_recs)))
    if fix_units and unit_recs and target_cha is None:
        rig_like = 0
        for rec in unit_recs:
            try:
                probe = UnitTocFile.from_bytes(rec.payload)
            except Exception:
                continue
            if len(probe.name_hashes) > 80:
                rig_like += 1
        if rig_like:
            report.warnings.append(
                tr("fix.cha_master_missing", lang=lang, count=rig_like, cha=CHA_AVATAR_ID_HEX)
            )
    cha_added_hashes: List[int] = []
    cha_rev_overrides: Dict[int, Tuple[Tuple[float, ...], Tuple[float, ...]]] = {}
    can_reverse_cha = False
    if reverse and fix_units and target_cha is not None:
        van_cha_b = game_index.get_bones(CHA_AVATAR_ID_HEX)
        if van_cha_b is not None:
            cha_rev_res = _resolve_reverse_target(CHA_AVATAR_ID_HEX, van_cha_b, snapshots, old_bones_override)
            if cha_rev_res is not None:
                rev_cha_b = cha_rev_res[0]
                rev_set = set(rev_cha_b.bone_hashes)
                cha_added_hashes = [h for h in van_cha_b.bone_hashes if h not in rev_set]
                cha_rev_overrides = snapshots.find_unit_node_overrides(CHA_AVATAR_ID_HEX, rev_cha_b.num_bones)
                can_reverse_cha = bool(cha_added_hashes or cha_rev_overrides)

    unit_tasks: List[Tuple[object, UnitTocFile, bool, Optional[UnitTocFile], int]] = []
    need_unit_55 = 0
    need_unit_origin = 0

    if (fix_units or fix_origins) and unit_recs:
        for rec in unit_recs:
            hx = f"{rec.file_id:016x}"
            try:
                u_toc = UnitTocFile.from_bytes(rec.payload)
            except Exception as exc:
                report.warnings.append(tr("fix.bad_unit", lang=lang, id=hx, err=exc))
                continue

            do_55 = False
            if fix_units and target_cha is not None:
                if reverse:
                    if can_reverse_cha:
                        rev_diff55 = u_toc.detect_cha_avatar_reverse_diff(
                            target_cha, cha_added_hashes, cha_rev_overrides
                        )
                        if rev_diff55 is not None:
                            removed55, restored55 = rev_diff55
                            report.details.append(
                                tr("fix.unit_55_rev_detail", lang=lang, uid=hx, removed=removed55, restored=restored55)
                            )
                            u_toc.downgrade_embedded_cha_avatar(target_cha, cha_added_hashes, cha_rev_overrides)
                            do_55 = True
                            need_unit_55 += 1
                else:
                    diff55 = u_toc.detect_cha_avatar_diff(target_cha)
                    if diff55 is not None:
                        added55, updated55 = diff55
                        report.details.append(
                            tr("fix.unit_55_detail", lang=lang, uid=hx, added=added55, updated=updated55)
                        )
                        u_toc.update_embedded_cha_avatar(target_cha)
                        do_55 = True
                        need_unit_55 += 1

            van_u: Optional[UnitTocFile] = None
            origin_cnt = 0
            if fix_origins:
                cand_van = game_index.get_vanilla_unit(hx)
                if cand_van is not None:
                    mismatches = u_toc.find_origin_mismatches(cand_van)
                    unmatched = u_toc.count_unmatched_render_meshes(cand_van)
                    if unmatched:
                        report.warnings.append(
                            tr("fix.origin_unmatched", lang=lang, uid=hx, count=unmatched)
                        )
                    if mismatches:
                        # Check GPU buffer availability if any mismatched mesh has vertices
                        gpu_err: Optional[str] = None
                        seen_slices = set()
                        unique_verts = 0
                        for mi, _, _, _ in mismatches:
                            if not mi.sections or mi.sections[0][2] == 0:
                                continue
                            v_off, v_cnt = mi.sections[0][1], mi.sections[0][2]
                            if gpu_bytes is None:
                                gpu_err = "missing .gpu_resources"
                                break
                            if mi.stream_index >= len(u_toc.stream_infos):
                                gpu_err = f"stream {mi.stream_index} out of range"
                                break
                            si = u_toc.stream_infos[mi.stream_index]
                            end_byte = rec.gpu_offset + si.vb_offset + (v_off + v_cnt) * si.vertex_stride
                            if end_byte > len(gpu_bytes):
                                gpu_err = f"truncated ({len(gpu_bytes)} < {end_byte})"
                                break
                            skey = (mi.stream_index, v_off, v_cnt)
                            if skey not in seen_slices:
                                seen_slices.add(skey)
                                unique_verts += v_cnt

                        if gpu_err is not None:
                            report.warnings.append(tr("fix.unit_no_gpu", lang=lang, uid=hx, err=gpu_err))
                        else:
                            van_u = cand_van
                            origin_cnt = len(mismatches)
                            need_unit_origin += origin_cnt
                            report.details.append(
                                tr(
                                    "fix.unit_origin_detail",
                                    lang=lang,
                                    uid=hx,
                                    meshes=origin_cnt,
                                    verts=unique_verts,
                                )
                            )

            if do_55 or van_u is not None:
                unit_tasks.append((rec, u_toc, do_55, van_u, origin_cnt))

    if not groups and not stale_ik_sms and not unit_tasks:
        report.status = "WARNING" if report.warnings else "OK"
        if unit_recs:
            key = "fix.all_matched_units_rev" if reverse else "fix.all_matched_units"
            report.details.append(
                tr(key, lang=lang, anims=len(anim_recs), sms=len(sm_recs), units=len(unit_recs))
            )
        else:
            key = "fix.all_matched_rev" if reverse else "fix.all_matched"
            report.details.append(tr(key, lang=lang, anims=len(anim_recs), sms=len(sm_recs)))
        return report, None, None

    # Resolve mapping for each mismatched (bones_id_hex, src_count)
    group_mappings: Dict[Tuple[str, int], Tuple[List[Optional[int]], BonesData, str]] = {}
    blocked_groups = set()
    for (bhx, old_cnt), anim_items in sorted(groups.items()):
        van_b = game_index.get_bones(bhx)
        assert van_b is not None

        # Guard: if mod overrides .bones with matching source count, warn & skip unless forced
        if bhx in local_bones and local_bones[bhx].num_bones == old_cnt and not force_custom_bones:
            blocked_groups.add((bhx, old_cnt))
            if reverse:
                report.warnings.append(
                    tr("fix.custom_bones_guard_rev", lang=lang, bhx=bhx, old_cnt=old_cnt)
                )
            else:
                report.warnings.append(
                    tr("fix.custom_bones_guard", lang=lang, bhx=bhx, old_cnt=old_cnt, new_cnt=van_b.num_bones)
                )
            continue

        if reverse:
            rev_res = _resolve_reverse_target(bhx, van_b, snapshots, old_bones_override)
            if rev_res is None:
                blocked_groups.add((bhx, old_cnt))
                continue
            target_b, src_kind, van_to_old, matched, removed = rev_res
            added = max(0, target_b.num_bones - matched)
            if src_kind == "override":
                how = tr("fix.how.rev_override", lang=lang, matched=matched, old_cnt=old_cnt, removed=removed, added=added)
            else:
                how = tr(
                    "fix.how.rev_snapshot",
                    lang=lang,
                    old_cnt=old_cnt,
                    new_cnt=target_b.num_bones,
                    matched=matched,
                    removed=removed,
                    added=added,
                )
            group_mappings[(bhx, old_cnt)] = (van_to_old, target_b, how)
            report.details.append(
                tr("fix.skeleton_detail", lang=lang, bhx=bhx, old_cnt=old_cnt, new_cnt=target_b.num_bones, how=how)
            )
            continue

        # Collect vanilla animation pairs for scoring / inference
        van_pairs: List[Tuple[AnimationAsset, AnimationAsset]] = []
        for rec, ma in anim_items:
            va = game_index.get_vanilla_animation(f"{rec.file_id:016x}")
            if va is not None and va.bone_count == van_b.num_bones:
                van_pairs.append((ma, va))

        old_to_new: Optional[List[Optional[int]]] = None
        how = ""

        # Priority 1: explicit --old-bones
        if old_bones_override is not None and old_bones_override.num_bones == old_cnt:
            old_to_new, matched, removed = _map_by_hashes_and_names(old_bones_override, van_b)
            how = tr("fix.how.override", lang=lang, matched=matched, old_cnt=old_cnt, removed=removed)

        # Priority 2: snapshots/bones_history.json
        if old_to_new is None:
            variants = snapshots.find_variants(bhx, old_cnt)
            if variants:
                chosen_v, old_to_new = _choose_best_snapshot(variants, van_b, van_pairs)
                matched = sum(1 for x in old_to_new if x is not None)
                removed = old_cnt - matched
                how = tr(
                    "fix.how.snapshot",
                    lang=lang,
                    old_cnt=old_cnt,
                    new_cnt=van_b.num_bones,
                    matched=matched,
                    added=van_b.num_bones - matched,
                    removed=removed,
                )

        # Priority 3: heuristic inference from vanilla animations
        if old_to_new is None and van_pairs:
            inferred_map, exact_frac, med_err = infer_bone_mapping_from_vanilla(van_pairs, old_cnt, van_b.num_bones)
            if exact_frac >= 0.70 or allow_low_confidence:
                old_to_new = inferred_map
                how = tr("fix.how.inferred", lang=lang, pct=exact_frac * 100, err=med_err)
            else:
                blocked_groups.add((bhx, old_cnt))
                report.warnings.append(
                    tr("fix.low_conf", lang=lang, bhx=bhx, old_cnt=old_cnt, new_cnt=van_b.num_bones, pct=exact_frac * 100)
                )
                continue

        if old_to_new is None:
            blocked_groups.add((bhx, old_cnt))
            report.warnings.append(
                tr("fix.no_mapping", lang=lang, bhx=bhx, old_cnt=old_cnt, new_cnt=van_b.num_bones)
            )
            continue

        group_mappings[(bhx, old_cnt)] = (old_to_new, van_b, how)
        report.details.append(
            tr("fix.skeleton_detail", lang=lang, bhx=bhx, old_cnt=old_cnt, new_cnt=van_b.num_bones, how=how)
        )

    if not group_mappings and not stale_ik_sms and not unit_tasks:
        report.status = "WARNING" if report.warnings else "OK"
        return report, None, None

    if dry_run:
        need_anim = sum(len(items) for gk, items in groups.items() if gk in group_mappings)
        report.status = "NEEDS_FIX"
        report.fixed_anims = need_anim
        report.fixed_sms = len(stale_ik_sms) + sum(
            1
            for _, sm, bhx, _ in parsed_sms
            if any(k[0] == bhx for k in group_mappings)
        )
        report.fixed_units = len(unit_tasks)
        report.fixed_origins = need_unit_origin
        return report, None, None

    # Perform in-place remapping on records
    fixed_anim_count = 0
    for rec, anim, bhx, van_b in parsed_anims:
        if not bhx or not van_b:
            continue
        gk = (bhx, anim.bone_count)
        if gk not in group_mappings:
            continue
        old_to_new, target_bones, _ = group_mappings[gk]
        rest_by_hash = game_index.get_unit_rest_poses(bhx)
        van_anim = game_index.get_vanilla_animation(f"{rec.file_id:016x}")

        def _new_pose(new_idx: int, is_add: bool) -> RawBoneInitialState:
            if is_add:
                return RawBoneInitialState.from_uncompressed([0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 1.0], [0.0, 0.0, 0.0])
            bhash = target_bones.bone_hashes[new_idx]
            if bhash in rest_by_hash:
                pos, rot, scale = rest_by_hash[bhash]
                return RawBoneInitialState.from_uncompressed(pos, rot, scale)
            if not reverse and van_anim is not None and new_idx < len(van_anim.initial_states):
                return van_anim.initial_states[new_idx]
            return RawBoneInitialState.from_uncompressed([0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 1.0], [1.0, 1.0, 1.0])

        anim.remap_bones(old_to_new, target_bones.num_bones, _new_pose)
        new_blob = anim.to_bytes()
        # Verify serialized animation right away
        check_a = AnimationAsset.from_bytes(new_blob)
        if check_a.bone_count != target_bones.num_bones or check_a.file_size != len(new_blob):
            raise RuntimeError(f"Animation {rec.file_id:016x} failed post-remap verification")
        rec.payload = new_blob
        rec.size = len(new_blob)
        fixed_anim_count += 1

    fixed_sm_count = 0
    for rec, sm_obj, bhx, van_b in parsed_sms:
        if not bhx or not van_b:
            continue
        target_gk = None
        for weights in sm_obj.blend_masks:
            cand_gk = (bhx, len(weights))
            if cand_gk in group_mappings:
                target_gk = cand_gk
                break
        if target_gk is None:
            for cand_gk in group_mappings:
                if cand_gk[0] == bhx:
                    target_gk = cand_gk
                    break
        if target_gk is not None:
            old_to_new, target_bones, _ = group_mappings[target_gk]
            van_sm = game_index.get_vanilla_sm(f"{rec.file_id:016x}")
            changed = sm_obj.remap_bones(old_to_new, target_bones.num_bones, vanilla_sm=van_sm)
            if changed:
                new_blob = sm_obj.to_bytes()
                StateMachineAsset(new_blob)
                rec.payload = new_blob
                rec.size = len(new_blob)
                fixed_sm_count += 1

    for rec, sm_obj, bhx, target_bones, ik_map in stale_ik_sms:
        van_sm = game_index.get_vanilla_sm(f"{rec.file_id:016x}")
        changed = sm_obj.remap_bones(
            ik_map,
            target_bones.num_bones,
            vanilla_sm=van_sm,
            remap_blend_masks=False,
            remap_ragdolls=False,
            remap_ik=True,
        )
        if changed:
            new_blob = sm_obj.to_bytes()
            StateMachineAsset(new_blob)
            rec.payload = new_blob
            rec.size = len(new_blob)
            fixed_sm_count += 1

    # Apply .unit 55-skeleton & origin fixes
    gpu_buf = bytearray(gpu_bytes) if gpu_bytes is not None else None
    gpu_modified = False
    fixed_unit_count = 0
    fixed_origin_count = 0
    for rec, u_toc, do_55, van_u, _ in unit_tasks:
        u_changed = do_55
        if van_u is not None:
            orig_fixed, _, g_mod = u_toc.reconfirm_origins(van_u, gpu_buf, gpu_offset=rec.gpu_offset)
            if orig_fixed > 0:
                fixed_origin_count += orig_fixed
                u_changed = True
            if g_mod:
                gpu_modified = True
        if u_changed:
            new_u = u_toc.to_bytes()
            UnitTocFile.from_bytes(new_u)
            rec.payload = new_u
            rec.size = len(new_u)
            fixed_unit_count += 1

    out_bytes = patch.to_bytes()
    # Full TOC round-trip sanity check
    recheck = PatchArchive.from_bytes(out_bytes)
    if len(recheck.records) != len(patch.records):
        raise RuntimeError("Rebuilt patch record count mismatch")

    report.status = "FIXED"
    report.fixed_anims = fixed_anim_count
    report.fixed_sms = fixed_sm_count
    report.fixed_units = fixed_unit_count
    report.fixed_origins = fixed_origin_count
    out_gpu = bytes(gpu_buf) if (gpu_modified and gpu_buf is not None) else None
    return report, out_bytes, out_gpu


def fix_targets(
    inputs: Sequence[Path],
    game_index: GameIndex,
    snapshots: BoneSnapshotStore,
    *,
    dry_run: bool = False,
    backup_root: Optional[Path] = None,
    old_bones_path: Optional[Path] = None,
    force_custom_bones: bool = False,
    allow_low_confidence: bool = False,
    fix_units: bool = True,
    fix_origins: bool = True,
    fix_anims: bool = True,
    zip_in_place: bool = False,
    reverse: bool = False,
    progress_cb: Optional[Callable[[str], None]] = None,
    lang: Optional[str] = None,
) -> List[PatchFixReport]:
    """Scan or repair a list of folders, .patch_* files, and .zip archives."""
    old_bones_override = BonesData.from_bytes(Path(old_bones_path).read_bytes()) if old_bones_path else None
    items = discover_inputs(inputs)
    if not items:
        return [
            PatchFixReport(
                source_label=", ".join(str(x) for x in inputs),
                status="ERROR",
                warnings=[tr("fix.no_targets", lang=lang)],
            )
        ]

    ts = time.strftime("%Y%m%d_%H%M%S")
    broot = (backup_root or (TOOL_ROOT / "backups")) / ts
    reports: List[PatchFixReport] = []

    for kind, path in items:
        if kind == "patch":
            if progress_cb:
                progress_cb(tr("fix.analyzing_patch", lang=lang, path=path))
            gpu_path = path.with_name(path.name + ".gpu_resources")
            gpu_bytes = gpu_path.read_bytes() if gpu_path.is_file() else None
            rep, out_bytes, out_gpu = process_patch_bundle(
                path.read_bytes(),
                str(path),
                game_index,
                snapshots,
                gpu_bytes=gpu_bytes,
                dry_run=dry_run,
                old_bones_override=old_bones_override,
                force_custom_bones=force_custom_bones,
                allow_low_confidence=allow_low_confidence,
                fix_units=fix_units,
                fix_origins=fix_origins,
                fix_anims=fix_anims,
                reverse=reverse,
                lang=lang,
            )
            if not dry_run and rep.status == "FIXED" and out_bytes is not None:
                bpath = broot / path.parent.name / path.name
                bpath.parent.mkdir(parents=True, exist_ok=True)
                if not bpath.exists():
                    shutil.copy2(path, bpath)
                path.write_bytes(out_bytes)
                if out_gpu is not None and gpu_path.is_file():
                    bgpu = broot / path.parent.name / gpu_path.name
                    if not bgpu.exists():
                        shutil.copy2(gpu_path, bgpu)
                    gpu_path.write_bytes(out_gpu)
                rep.backup_path = str(bpath)
                rep.output_path = str(path)
            reports.append(rep)

        elif kind == "zip":
            if progress_cb:
                progress_cb(tr("fix.analyzing_zip", lang=lang, path=path))
            try:
                with zipfile.ZipFile(path, "r") as zin:
                    all_names = zin.namelist()
                    lower_map = {n.lower(): n for n in all_names}
                    patch_members = [n for n in all_names if PATCH_NAME_RE.match(Path(n).name)]
                    if not patch_members:
                        reports.append(
                            PatchFixReport(
                                source_label=str(path),
                                status="OK",
                                details=[tr("fix.zip_empty", lang=lang)],
                            )
                        )
                        continue

                    replacements: Dict[str, bytes] = {}
                    sub_reports: List[PatchFixReport] = []
                    for member in patch_members:
                        mbytes = zin.read(member)
                        gpu_member = lower_map.get((member + ".gpu_resources").lower())
                        mgpu = zin.read(gpu_member) if gpu_member else None
                        mrep, mout, mout_gpu = process_patch_bundle(
                            mbytes,
                            f"{path.name}::{member}",
                            game_index,
                            snapshots,
                            gpu_bytes=mgpu,
                            dry_run=dry_run,
                            old_bones_override=old_bones_override,
                            force_custom_bones=force_custom_bones,
                            allow_low_confidence=allow_low_confidence,
                            fix_units=fix_units,
                            fix_origins=fix_origins,
                            fix_anims=fix_anims,
                            reverse=reverse,
                            lang=lang,
                        )
                        sub_reports.append(mrep)
                        if not dry_run and mrep.status == "FIXED" and mout is not None:
                            replacements[member] = mout
                            if mout_gpu is not None and gpu_member is not None:
                                replacements[gpu_member] = mout_gpu

                agg = PatchFixReport(
                    source_label=str(path),
                    total_anims=sum(r.total_anims for r in sub_reports),
                    fixed_anims=sum(r.fixed_anims for r in sub_reports),
                    fixed_sms=sum(r.fixed_sms for r in sub_reports),
                    total_units=sum(r.total_units for r in sub_reports),
                    fixed_units=sum(r.fixed_units for r in sub_reports),
                    fixed_origins=sum(r.fixed_origins for r in sub_reports),
                    status="OK",
                )
                for r in sub_reports:
                    agg.details.extend([f"[{Path(r.source_label).name}] {d}" for d in r.details])
                    agg.warnings.extend([f"[{Path(r.source_label).name}] {w}" for w in r.warnings])

                if dry_run:
                    if any(r.status == "NEEDS_FIX" for r in sub_reports):
                        agg.status = "NEEDS_FIX"
                    elif agg.warnings:
                        agg.status = "WARNING"
                elif replacements:
                    suffix = "reversed" if reverse else "fixed"
                    target_zip = path if zip_in_place else path.with_name(f"{path.stem}_{suffix}.zip")
                    if zip_in_place:
                        bpath = broot / path.name
                        bpath.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(path, bpath)
                        agg.backup_path = str(bpath)
                    tmp_zip = target_zip.with_suffix(".zip.tmp")
                    with zipfile.ZipFile(path, "r") as zin, zipfile.ZipFile(tmp_zip, "w") as zout:
                        for info in zin.infolist():
                            data = replacements.get(info.filename, zin.read(info.filename))
                            new_info = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                            new_info.external_attr = info.external_attr
                            zout.writestr(new_info, data, compress_type=info.compress_type)
                    if target_zip.exists():
                        target_zip.unlink()
                    tmp_zip.rename(target_zip)
                    agg.status = "FIXED"
                    agg.output_path = str(target_zip)
                elif agg.warnings:
                    agg.status = "WARNING"

                reports.append(agg)
            except Exception as exc:
                reports.append(
                    PatchFixReport(
                        source_label=str(path),
                        status="ERROR",
                        warnings=[tr("fix.zip_err", lang=lang, err=exc)],
                    )
                )

    return reports
