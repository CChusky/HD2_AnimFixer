"""Bilingual command-line interface for HD2 Animation & Skeleton Fixer."""

from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path
from typing import List, Optional

from . import __version__
from .fixer import PatchFixReport, fix_targets
from .game_index import BoneSnapshotStore, GameIndex, find_game_data_dir
from .i18n import detect_system_lang, set_default_lang, tr


def format_report(rep: PatchFixReport, lang: Optional[str] = None) -> str:
    tag = tr(f"status.{rep.status}", lang=lang)
    lines = [
        tr(
            "cli.report_line",
            lang=lang,
            tag=tag,
            label=rep.source_label,
            total=rep.total_anims,
            fixed=rep.fixed_anims,
            sms=rep.fixed_sms,
            units=f"{rep.fixed_units}/{rep.total_units}",
            origins=rep.fixed_origins,
        )
    ]
    for d in rep.details:
        lines.append(f"  - {d}")
    for w in rep.warnings:
        lines.append(tr("cli.warn_prefix", lang=lang, w=w))
    if rep.backup_path:
        lines.append(tr("cli.backup_line", lang=lang, p=rep.backup_path))
    if rep.output_path and rep.output_path != rep.source_label:
        lines.append(tr("cli.output_line", lang=lang, p=rep.output_path))
    return "\n".join(lines)


def _extract_pre_lang(argv: Optional[List[str]]) -> str:
    if argv:
        for i, tok in enumerate(argv):
            if tok in ("--lang", "-l") and i + 1 < len(argv):
                val = argv[i + 1].lower()
                if val in ("zh", "en"):
                    return val
            elif tok.startswith("--lang="):
                val = tok.split("=", 1)[1].lower()
                if val in ("zh", "en"):
                    return val
    return detect_system_lang()


def build_parser(lang: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hd2_anim_fix", description=tr("cli.desc", lang=lang))
    p.add_argument("targets", nargs="*", help=tr("cli.arg.targets", lang=lang))
    p.add_argument("--gui", action="store_true", help=tr("cli.arg.gui", lang=lang))
    p.add_argument("-l", "--lang", choices=("auto", "zh", "en"), default="auto", help=tr("cli.arg.lang", lang=lang))
    p.add_argument("-n", "--check", "--dry-run", dest="dry_run", action="store_true", help=tr("cli.arg.check", lang=lang))
    p.add_argument("-r", "--reverse", action="store_true", help=tr("cli.arg.reverse", lang=lang))
    p.add_argument("--game-data", type=Path, default=None, help=tr("cli.arg.game_data", lang=lang))
    p.add_argument("--old-bones", type=Path, default=None, help=tr("cli.arg.old_bones", lang=lang))
    p.add_argument("--zip-in-place", action="store_true", help=tr("cli.arg.zip_inplace", lang=lang))
    p.add_argument("--force-custom-bones", action="store_true", help=tr("cli.arg.force_custom", lang=lang))
    p.add_argument("--no-units", dest="fix_units", action="store_false", default=True, help=tr("cli.arg.no_units", lang=lang))
    p.add_argument("--no-origins", dest="fix_origins", action="store_false", default=True, help=tr("cli.arg.no_origins", lang=lang))
    p.add_argument("--no-anims", dest="fix_anims", action="store_false", default=True, help=tr("cli.arg.no_anims", lang=lang))
    p.add_argument("--allow-low-confidence", action="store_true", help=tr("cli.arg.allow_low", lang=lang))
    p.add_argument("--snapshot", action="store_true", help=tr("cli.arg.snapshot", lang=lang))
    p.add_argument("--rebuild-index", action="store_true", help=tr("cli.arg.rebuild", lang=lang))
    return p


def main(argv: Optional[List[str]] = None) -> int:
    no_console = sys.stdout is None
    if sys.stdout is None:
        sys.stdout = io.StringIO()
    if sys.stderr is None:
        sys.stderr = io.StringIO()

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    lang = _extract_pre_lang(raw_argv)
    set_default_lang(lang)
    parser = build_parser(lang)
    args = parser.parse_args(raw_argv)
    if args.lang != "auto":
        lang = set_default_lang(args.lang)

    frozen_gui_drop = (
        getattr(sys, "frozen", False)
        and no_console
        and not args.dry_run
        and not args.snapshot
        and not args.rebuild_index
    )
    if args.gui or frozen_gui_drop or (not args.targets and not args.snapshot and not args.rebuild_index):
        from .gui import launch_gui
        launch_gui(
            initial_paths=[Path(t) for t in args.targets],
            game_data=args.game_data,
            lang=lang,
            reverse=args.reverse,
        )
        return 0

    data_dir = find_game_data_dir(args.game_data)
    if not data_dir:
        print(tr("err.no_game_data", lang=lang), file=sys.stderr)
        return 2

    print(tr("cli.version_banner", lang=lang, version=__version__))
    print(tr("cli.game_dir", lang=lang, path=data_dir))
    with GameIndex(data_dir, progress_cb=print, force_rebuild=args.rebuild_index, lang=lang) as gi:
        snapshots = BoneSnapshotStore()
        if args.snapshot:
            added, total = snapshots.snapshot_from_game(gi)
            print(tr("cli.snap_saved", lang=lang, added=added, total=total, path=snapshots.path))
            if not args.targets:
                return 0

        reports = fix_targets(
            [Path(t) for t in args.targets],
            gi,
            snapshots,
            dry_run=args.dry_run,
            old_bones_path=args.old_bones,
            force_custom_bones=args.force_custom_bones,
            allow_low_confidence=args.allow_low_confidence,
            fix_units=args.fix_units,
            fix_origins=args.fix_origins,
            fix_anims=args.fix_anims,
            zip_in_place=args.zip_in_place,
            reverse=args.reverse,
            progress_cb=print,
            lang=lang,
        )

    print(tr("cli.summary_hdr", lang=lang))
    has_err = False
    for rep in reports:
        print(format_report(rep, lang=lang))
        if rep.status == "ERROR":
            has_err = True
    return 1 if has_err else 0
