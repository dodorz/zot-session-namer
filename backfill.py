#!/usr/bin/env python3
"""Backfill zot session titles with the session-namer logic.

Renames sessions that already exist on this machine, using the same
digest, model prompt, format and rename record as the live extension.
The extension itself only sees sessions while it is running, so this
script is the one-shot version for the back catalogue.

Usage:
    ./backfill.py                 # rename every non-empty session
    ./backfill.py --dry-run       # preview titles, write nothing
    ./backfill.py --limit 3       # try it on a few sessions
    ./backfill.py --cwd ~/proj    # only sessions for one directory
    ./backfill.py --force         # also overwrite human-set titles

Requires the same prerequisites as the extension: zot on PATH and a
configured provider. Stop zot first if you want zero risk of writing to
a session that is being appended to concurrently (the script only
appends complete records, which is what zot itself does).
"""

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

import session_namer as sn  # noqa: E402


def zot_env_config():
    path = os.path.join(sn.zot_home(), "config.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_sessions(cwd_filter, alias_filter=None):
    base = os.path.join(sn.zot_home(), "sessions")
    found = []
    if not os.path.isdir(base):
        return found
    for root, _dirs, files in os.walk(base):
        for name in sorted(files):
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(root, name)
            meta = sn.file_meta(path)
            cwd = meta.get("cwd") or ""
            alias = meta.get("alias") or name[len("named-") : -len(".jsonl")]
            if cwd_filter and os.path.abspath(os.path.expanduser(cwd_filter)) != cwd:
                continue
            if alias_filter and alias != alias_filter:
                continue
            found.append((path, meta))
    found.sort(key=lambda item: os.path.getmtime(item[0]))
    return found


def title_state(path):
    """Return (last rename title, last title came from this tool, is human-set)."""
    last = ""
    ours = False
    human = False
    for rec in sn.read_records(path):
        if rec.get("type") == "rename" and rec.get("explicit"):
            last = str(rec.get("title") or "").strip()
            if rec.get("source") == sn.PLUGIN_SOURCE:
                ours = True
                human = False
            else:
                ours = False
                human = True
    return last, ours, human


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="preview only")
    ap.add_argument("--force", action="store_true", help="overwrite human-set titles")
    ap.add_argument(
        "--allow-open",
        action="store_true",
        help="also write sessions a running zot has open (unsafe: zot overwrites them)",
    )
    ap.add_argument("--cwd", help="only sessions whose cwd matches this path")
    ap.add_argument("--alias", help="only this session alias (file stem without named-)")
    ap.add_argument("--limit", type=int, help="stop after N renamed sessions")
    ap.add_argument("--provider", help="override the host provider")
    ap.add_argument("--model", help="override the host model (or provider/model)")
    ap.add_argument("--timeout", type=int, help="per-session model timeout in seconds")
    args = ap.parse_args()

    sn.CFG = sn.load_config(str(REPO))
    host_cfg = zot_env_config()
    sn.HOST.update(
        {
            "provider": args.provider or host_cfg.get("provider", ""),
            "model": args.model or host_cfg.get("model", ""),
            "extension_dir": str(REPO),
            "cwd": str(REPO),
        }
    )
    if args.model:
        sn.CFG["model"] = args.model
    if args.timeout:
        sn.CFG["timeoutSeconds"] = args.timeout

    sessions = load_sessions(args.cwd, args.alias)
    if not sessions:
        print("no sessions found under", os.path.join(sn.zot_home(), "sessions"))
        return 1

    planned = []
    for path, meta in sessions:
        entries, users, _ours_title, _ours_turn, _locked = sn.seed_from_file(path)
        last, ours, human = title_state(path)
        alias = meta.get("alias") or os.path.basename(path)
        if users == 0 or not entries:
            print("skip  %-24s empty session" % alias)
            continue
        if sn.writer_is_open(path) and not args.allow_open:
            print("skip  %-24s open in a running zot (close it and rerun)" % alias)
            continue
        if human and not args.force:
            print("keep  %-24s human title: %s" % (alias, last))
            continue
        if ours and not args.force:
            print("skip  %-24s already named: %s" % (alias, last))
            continue
        planned.append((path, meta, entries, users, last))

    if args.limit:
        planned = planned[: args.limit]

    if not planned:
        print("nothing to rename")
        return 0

    print("\n%d session(s) to name%s\n" % (len(planned), " [dry run]" if args.dry_run else ""))
    renamed = 0
    failed = 0
    for index, (path, meta, entries, users, old) in enumerate(planned, 1):
        alias = meta.get("alias") or os.path.basename(path)
        sn.STATE["entries"] = list(entries)
        sn.STATE["user_turns"] = users
        sn.STATE["session_id"] = meta.get("id") or ""
        sn.STATE["cwd"] = meta.get("cwd") or ""

        digest = sn.build_digest()
        parts = sn.ask_model(digest)
        if not parts:
            kind, topic, progress = sn.heuristic_parts(digest)
            parts = {"type": kind, "topic": topic, "progress": progress}
            source = "heuristic"
        else:
            source = "model"
        title = sn.compose_title(parts)

        if title == old:
            print("[%d/%d] same  %-22s %s" % (index, len(planned), alias, title))
            continue
        if args.dry_run:
            print("[%d/%d] would %-22s %s" % (index, len(planned), alias, title))
            if old:
                print("           was: %s" % old)
            continue
        try:
            sn.append_title(path, title)
        except Exception as exc:
            failed += 1
            print("[%d/%d] FAIL  %-22s %s" % (index, len(planned), alias, exc))
            continue
        renamed += 1
        print("[%d/%d] named %-22s %s  (%s)" % (index, len(planned), alias, title, source))
        if old:
            print("           was: %s" % old)

    if args.dry_run:
        print("\ndry run: nothing written")
    else:
        print("\nrenamed %d, failed %d" % (renamed, failed))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
