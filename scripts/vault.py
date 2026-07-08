#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
claude-vault — back up, migrate, and recover Claude Code account data.

Cross-platform (macOS / Linux / Windows). Python 3.8+ standard library only.

Subcommands:
  backup    Snapshot ~/.claude into an archive (login credentials excluded by default).
  restore   One-click restore to a new machine/account (protects the new login; dry-run by default).
  rehome    Re-file mislocated conversations on this machine by their real cwd.
  status    Show snapshot health and whether scheduled backup is installed.
  schedule  Install/remove a daily backup (macOS launchd / Linux cron / Windows prints the command).

Built for the "recover content on a fresh account after a ban" scenario:
  * Credential safety: restore never writes .credentials.json and keeps the target machine's
    account fields (oauthAccount / userID) in .claude.json, so it won't break the new login
    or re-link the banned old account.
  * Cross-machine remap: sessions are filed under a slug derived from their cwd; after moving
    machine/username the old slug no longer matches, so this tool recomputes the slug (and can
    rewrite the in-file cwd) to make `claude --resume` find them again.
  * Safety: every move/rewrite is dry-run by default (prints a plan + writes a manifest);
    --apply performs it; restore auto-creates a pre-restore snapshot for rollback.

All paths are derived at runtime from Path.home(); the distributed source contains no user info.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple


# ----------------------------------------------------------------------------
# Paths & constants (all derived from HOME at runtime — no hardcoded user info)
# ----------------------------------------------------------------------------
HOME = Path.home()
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", HOME / ".claude"))
VAULT_DIR = Path(os.environ.get("CLAUDE_VAULT_DIR", HOME / ".claude-vault"))
SNAP_DIR = VAULT_DIR / "snapshots"
MANIFEST_DIR = VAULT_DIR / "manifests"
LOG_FILE = VAULT_DIR / "vault.log"

SCHED_LABEL = "com.claudevault.backup"  # generic label, not user-specific

# Claude Code's project-dir slug rule: replace every non-[A-Za-z0-9] char in the
# cwd with '-' (including '/', '-', '.', CJK, ...); no collapsing of runs, no
# trimming, no case change.
SLUG_RE = re.compile(r"[^A-Za-z0-9]")

# Field inside a session .jsonl that records the working directory.
CWD_RE = re.compile(r'"cwd"\s*:\s*"((?:\\.|[^"\\])*)"')

# Directory names / suffixes excluded from snapshots (regenerable or irrelevant bulk).
EXCLUDE_NAMES = {"node_modules", ".build", "DerivedData", "build",
                 "__pycache__", ".git", ".DS_Store"}
EXCLUDE_SUFFIX = {".pyc"}

# The real secret file: never backed up / restored by default.
CREDENTIAL_FILES = {".credentials.json"}
# Account-identity fields in .claude.json: kept from the TARGET machine on restore
# so the freshly logged-in account is not clobbered by the old one.
ACCOUNT_KEYS = {"oauthAccount", "userID", "organizationUuid"}


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------
def log(msg: str) -> None:
    line = f"{datetime.now().isoformat(timespec='seconds')}  {msg}"
    print(line)
    try:
        VAULT_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.1f}{unit}" if unit != "B" else f"{int(num)}B"
        num /= 1024
    return f"{num:.1f}TB"


def slugify(path: str) -> str:
    """Reproduce how Claude Code turns a cwd into its projects/ subdirectory name."""
    return SLUG_RE.sub("-", str(path))


def have(binary: str) -> bool:
    return shutil.which(binary) is not None


def ts() -> str:
    return datetime.now().strftime("%Y-%m-%d_%H%M%S")


def find_cwd_in_jsonl(path: Path, max_lines: int = 5000) -> Optional[str]:
    """Stream a session file and return the first cwd (unescaped), or None."""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for i, line in enumerate(fh):
                if i >= max_lines:
                    break
                m = CWD_RE.search(line)
                if m:
                    try:
                        return json.loads('"' + m.group(1) + '"')
                    except json.JSONDecodeError:
                        return m.group(1)
    except OSError:
        return None
    return None


def iter_session_files(projects_dir: Path) -> Iterable[Path]:
    if not projects_dir.is_dir():
        return
    for proj in sorted(projects_dir.iterdir()):
        if proj.is_dir():
            for f in sorted(proj.glob("*.jsonl")):
                yield f


def write_manifest(name: str, header: Dict[str, str], rows: List[Tuple[str, ...]]) -> Path:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    out = MANIFEST_DIR / f"{name}_{ts()}.tsv"
    with open(out, "w", encoding="utf-8") as fh:
        for k, v in header.items():
            fh.write(f"# {k}: {v}\n")
        for row in rows:
            fh.write("\t".join(str(c) for c in row) + "\n")
    return out


def safe_extract(tar: tarfile.TarFile, dest: Path) -> None:
    """Single forward-pass, traversal-safe extraction.

    Works with streaming archives (mode 'r|', which cannot seek backwards) and
    on Python 3.8+ (no reliance on the 3.12 filter='data' argument)."""
    dest = dest.resolve()
    base = str(dest) + os.sep
    for member in tar:  # streaming yields members in archive order; extract as we go
        target = (dest / member.name).resolve()
        if not (str(target).startswith(base) or target == dest):
            raise RuntimeError(f"archive contains an out-of-bounds path, aborting: {member.name}")
        if member.islnk() or member.issym():
            link_target = (target.parent / member.linkname).resolve()
            if not (str(link_target).startswith(base) or link_target == dest):
                continue  # skip links pointing outside the archive
        elif not (member.isfile() or member.isdir()):
            continue  # data-only policy: skip FIFOs, devices, and other special members
        tar.extract(member, dest)


# ----------------------------------------------------------------------------
# Compression / decompression (prefer zstd, fall back to gzip; restore reads both)
# ----------------------------------------------------------------------------
def _tar_filter(tarinfo: tarfile.TarInfo, include_credentials: bool):
    name = tarinfo.name
    base = os.path.basename(name)
    if base in EXCLUDE_NAMES:
        return None
    if any(part in EXCLUDE_NAMES for part in name.split("/")):
        return None
    if os.path.splitext(base)[1] in EXCLUDE_SUFFIX:
        return None
    if not include_credentials and base in CREDENTIAL_FILES:
        return None
    return tarinfo


def create_archive(src_dir: Path, out_path: Path, use_zstd: bool,
                   include_credentials: bool) -> None:
    arcname = src_dir.name  # e.g. ".claude"
    flt = lambda ti: _tar_filter(ti, include_credentials)
    if use_zstd:
        proc = subprocess.Popen(["zstd", "-3", "-T0", "-q", "-o", str(out_path)],
                                stdin=subprocess.PIPE)
        try:
            with tarfile.open(fileobj=proc.stdin, mode="w|") as tar:
                tar.add(str(src_dir), arcname=arcname, filter=flt)
        finally:
            if proc.stdin:
                proc.stdin.close()
            proc.wait()
        if proc.returncode != 0:
            raise RuntimeError("zstd compression failed")
    else:
        with tarfile.open(str(out_path), "w:gz") as tar:
            tar.add(str(src_dir), arcname=arcname, filter=flt)


def open_archive_for_read(archive: Path) -> Tuple[tarfile.TarFile, Optional[subprocess.Popen]]:
    """Return (TarFile, proc). For .zst prefer the zstandard module, else the zstd binary."""
    name = archive.name
    if name.endswith(".tar.gz") or name.endswith(".tgz"):
        return tarfile.open(str(archive), "r:gz"), None
    if name.endswith(".tar"):
        return tarfile.open(str(archive), "r:"), None
    if name.endswith(".tar.zst") or name.endswith(".zst"):
        try:
            import zstandard  # type: ignore
            dctx = zstandard.ZstdDecompressor()
            fh = open(archive, "rb")
            reader = dctx.stream_reader(fh)
            return tarfile.open(fileobj=reader, mode="r|"), None
        except ImportError:
            if not have("zstd"):
                raise RuntimeError(
                    "Need to decompress .zst but neither the 'zstandard' Python module "
                    "nor the 'zstd' command is available.\n"
                    "  macOS:  brew install zstd\n"
                    "  Debian: sudo apt install zstd\n"
                    "  or:     pip install zstandard")
            proc = subprocess.Popen(["zstd", "-d", "-c", str(archive)],
                                    stdout=subprocess.PIPE)
            return tarfile.open(fileobj=proc.stdout, mode="r|"), proc
    raise RuntimeError(f"unrecognized archive format: {archive.name}")


# ----------------------------------------------------------------------------
# backup
# ----------------------------------------------------------------------------
def cmd_backup(args: argparse.Namespace) -> int:
    if not CLAUDE_DIR.is_dir():
        log(f"Claude directory not found: {CLAUDE_DIR}")
        return 1
    if args.keep < 1:
        log("--keep must be >= 1.")
        return 1
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    use_zstd = (not args.gzip) and have("zstd")
    ext = "tar.zst" if use_zstd else "tar.gz"
    out = SNAP_DIR / f"claude-vault-{ts()}.{ext}"
    cred_note = "" if args.include_credentials else " (credentials excluded)"
    log(f"Backing up {CLAUDE_DIR}  ->  {out}{cred_note}")
    t0 = time.time()
    create_archive(CLAUDE_DIR, out, use_zstd, args.include_credentials)
    size = out.stat().st_size
    log(f"Done {human_size(size)} in {time.time()-t0:.1f}s")

    # Rotate: keep newest N
    snaps = sorted(SNAP_DIR.glob("claude-vault-*.tar.*"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    for old in snaps[args.keep:]:
        log(f"Rotated out old snapshot: {old.name}")
        old.unlink(missing_ok=True)
    return 0


# ----------------------------------------------------------------------------
# rehome — re-file sessions on this machine
# ----------------------------------------------------------------------------
def plan_rehome(projects_dir: Path) -> Tuple[List[Tuple[str, str, str, str]], int, int]:
    """Return (rows, no_cwd, conflict). row = (action, src, dst, cwd)."""
    rows: List[Tuple[str, str, str, str]] = []
    no_cwd = 0
    conflict = 0
    for f in iter_session_files(projects_dir):
        cwd = find_cwd_in_jsonl(f)
        if not cwd:
            no_cwd += 1
            continue
        correct = slugify(cwd)
        if f.parent.name == correct:
            continue
        dst = projects_dir / correct / f.name
        if dst.exists():
            rows.append(("SKIP-EXISTS", str(f), str(dst), cwd))
            conflict += 1
        else:
            rows.append(("MOVE", str(f), str(dst), cwd))
    return rows, no_cwd, conflict


def cmd_rehome(args: argparse.Namespace) -> int:
    projects = CLAUDE_DIR / "projects"
    rows, no_cwd, conflict = plan_rehome(projects)
    moves = [r for r in rows if r[0] == "MOVE"]
    log(f"Scanning {projects}")
    log(f"  to re-home {len(moves)}, name-clash skipped {conflict}, no-cwd skipped {no_cwd}")
    for action, src, dst, cwd in rows[:40]:
        print(f"  [{action}] {Path(src).parent.name}/{Path(src).name}"
              f"  ->  {Path(dst).parent.name}/  (cwd={cwd})")
    if len(rows) > 40:
        print(f"  ... {len(rows)-40} more in manifest")

    mf = write_manifest("rehome", {
        "mode": "APPLY" if args.apply else "DRY-RUN",
        "projects_dir": str(projects),
        "moves": str(len(moves)), "conflicts": str(conflict), "no_cwd": str(no_cwd),
    }, rows)
    log(f"manifest: {mf}")

    if not args.apply:
        log("Dry-run — nothing changed. Re-run with --apply once the plan looks right.")
        return 0
    done = 0
    for action, src, dst, _ in rows:
        if action != "MOVE":
            continue
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(src, dst)
        done += 1
    log(f"Re-homed {done} session files.")
    return 0


# ----------------------------------------------------------------------------
# restore — one-click restore from a snapshot (ban -> fresh account)
# ----------------------------------------------------------------------------
def detect_old_home(cwds: List[str]) -> Optional[str]:
    """Guess the old machine's home prefix (/Users/x, /home/x, C:\\Users\\x) from cwds."""
    pats = [re.compile(r"^(/Users/[^/]+)"),
            re.compile(r"^(/home/[^/]+)"),
            re.compile(r"^([A-Za-z]:\\Users\\[^\\]+)")]
    counts: Dict[str, int] = {}
    for c in cwds:
        for p in pats:
            m = p.match(c)
            if m:
                counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    if not counts:
        return None
    return max(counts, key=counts.get)


def merge_claude_json(backup_json: Path, target_json: Path, apply: bool,
                      mode: str, overwrite: bool) -> List[str]:
    """Reconcile .claude.json without clobbering the target machine's account/settings.

    content mode (default): target-first — keep ALL existing target keys, only fill keys
      that are MISSING on the target from the backup. Existing settings are never replaced.
    full / --overwrite: backup content wins, but the account identity is always taken from
      the target so a fresh login is never broken or re-linked to the old account.
    """
    notes = []
    try:
        bj = json.loads(backup_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ["skip .claude.json (unparseable in backup)"]
    if not isinstance(bj, dict):
        return ["skip .claude.json (not an object)"]
    tj = {}
    target_exists = target_json.exists()
    if target_exists:
        try:
            loaded = json.loads(target_json.read_text(encoding="utf-8"))
            tj = loaded if isinstance(loaded, dict) else {}
        except (OSError, json.JSONDecodeError):
            tj = {}
    # The old account's identity must never enter the restored config.
    for k in ACCOUNT_KEYS:
        bj.pop(k, None)

    additive = target_exists and mode == "content" and not overwrite
    if additive:
        merged = {**bj, **tj}   # target wins on every conflict; backup only fills gaps
        notes.append("content mode: kept all existing .claude.json keys, filled only missing ones")
    else:
        merged = dict(bj)
        if target_exists:
            notes.append("full/overwrite mode: backup .claude.json wins (account identity kept from target)")
    # Account identity always comes from the target machine, never the backup.
    for k in ACCOUNT_KEYS:
        if k in tj:
            merged[k] = tj[k]
    if not any(k in tj for k in ACCOUNT_KEYS):
        notes.append("WARNING: target .claude.json has no account identity — sign in to the new account first")
    if apply:
        if target_exists:
            bak = target_json.with_suffix(f".json.pre-vault-{ts()}")
            shutil.copy2(target_json, bak)
            notes.append(f"backed up existing .claude.json as {bak.name}")
        target_json.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        notes.append("wrote .claude.json")
    else:
        notes.append("[dry-run] would write .claude.json (account identity protected)")
    return notes


def cmd_restore(args: argparse.Namespace) -> int:
    # 1) pick the archive
    if args.archive == "latest":
        snaps = sorted(SNAP_DIR.glob("claude-vault-*.tar.*"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        if not snaps:
            log(f"No snapshot found in {SNAP_DIR}. Use: restore <archive-path>.")
            return 1
        archive = snaps[0]
    else:
        archive = Path(args.archive).expanduser()
    if not archive.exists():
        log(f"Archive not found: {archive}")
        return 1
    mode_tag = "APPLY" if args.apply else "DRY-RUN"
    log(f"Restoring from {archive.name}  mode={args.mode}  {mode_tag}")

    # 2) pre-restore safety snapshot (only when applying)
    if args.apply and not args.no_safety and CLAUDE_DIR.is_dir():
        SNAP_DIR.mkdir(parents=True, exist_ok=True)
        safety = SNAP_DIR / f"pre-restore-{ts()}.tar.gz"
        log(f"Creating pre-restore snapshot first: {safety.name}")
        create_archive(CLAUDE_DIR, safety, use_zstd=False, include_credentials=False)

    # 3) extract to a temp dir
    tmp = Path(tempfile.mkdtemp(prefix="claude-vault-"))
    tar, proc = open_archive_for_read(archive)
    try:
        safe_extract(tar, tmp)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)  # never leave a temp dir behind on failure
        raise
    finally:
        tar.close()
        if proc:
            proc.wait()
    src_root = tmp / ".claude"
    if not src_root.is_dir():
        # tolerate archives packed without a top-level .claude
        src_root = tmp
    src_projects = src_root / "projects"

    rows: List[Tuple[str, ...]] = []

    # 4) work out the home remap
    sample_cwds: List[str] = []
    for f in iter_session_files(src_projects):
        c = find_cwd_in_jsonl(f)
        if c:
            sample_cwds.append(c)
        if len(sample_cwds) >= 200:
            break
    old_home = args.old_home or detect_old_home(sample_cwds)
    new_home = args.new_home or str(HOME)
    remap = bool(old_home) and old_home != new_home and not args.no_remap
    if old_home:
        log(f"Detected old-machine home prefix: {old_home}")
    log(f"This machine home: {new_home}  ->  {'remap ON' if remap else 'no remap'}")

    # 5) walk archive contents, decide each file's destination
    if args.apply:  # dry-run must not create the target config directory
        CLAUDE_DIR.mkdir(parents=True, exist_ok=True)
    sessions = 0
    field_changes = 0
    for f in iter_session_files(src_projects):
        cwd = find_cwd_in_jsonl(f) or ""
        new_cwd = _remap_path(cwd, old_home, new_home) if (remap and cwd) else cwd
        target_slug = slugify(new_cwd) if new_cwd else f.parent.name
        dst = CLAUDE_DIR / "projects" / target_slug / f.name
        action = "SESSION"
        if dst.exists():
            action = "SESSION-SKIP"
        rows.append((action, str(f.relative_to(src_root)), str(dst), cwd, new_cwd))
        if args.apply and action == "SESSION":
            dst.parent.mkdir(parents=True, exist_ok=True)
            if remap and new_cwd != cwd:
                field_changes += _copy_jsonl_remapped(f, dst, old_home, new_home)
            else:
                shutil.copy2(f, dst)
        sessions += 1

    # 6) everything else (skills / memory / CLAUDE.md / settings ...) per mode
    for path in _walk_non_projects(src_root):
        rel = path.relative_to(src_root)
        base = path.name
        if base in CREDENTIAL_FILES:
            rows.append(("SKIP-CRED", str(rel), "", "", ""))
            continue
        if base == ".claude.json":
            for note in merge_claude_json(path, CLAUDE_DIR / ".claude.json",
                                          args.apply, args.mode, args.overwrite):
                rows.append(("CLAUDE-JSON", str(rel), note, "", ""))
            continue
        dst = CLAUDE_DIR / rel
        exists = dst.exists()
        if exists and args.mode == "content" and not args.overwrite:
            # content mode keeps existing config so the fresh account's settings stay intact
            rows.append(("KEEP-TARGET", str(rel), str(dst), "", ""))
            continue
        rows.append(("FILE-OVERWRITE" if exists else "FILE-NEW", str(rel), str(dst), "", ""))
        if args.apply:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dst)

    # 7) manifest + wrap up
    new_sessions = sum(1 for r in rows if r[0] == "SESSION")
    skip_sessions = sum(1 for r in rows if r[0] == "SESSION-SKIP")
    log(f"Sessions: {new_sessions} new, {skip_sessions} already present skipped (scanned {sessions})")
    if remap:
        log(f"Remap: rewrote cwd in {field_changes} session field(s)")
    mf = write_manifest("restore", {
        "archive": str(archive), "mode": args.mode,
        "apply": str(args.apply), "remap": str(remap),
        "old_home": old_home or "", "new_home": new_home,
        "new_sessions": str(new_sessions),
        "remap_field_changes": str(field_changes),
    }, rows)
    log(f"manifest: {mf}")
    shutil.rmtree(tmp, ignore_errors=True)

    if not args.apply:
        log("Dry-run — ~/.claude not touched. Re-run with --apply after checking the manifest.")
    else:
        log("Restore complete. Restart Claude Code; `claude --resume` should list your history.")
    return 0


def _walk_non_projects(root: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDE_NAMES]
        rel = Path(dirpath).relative_to(root)
        if rel.parts and rel.parts[0] == "projects":
            continue
        for fn in filenames:
            if os.path.splitext(fn)[1] in EXCLUDE_SUFFIX:
                continue
            yield Path(dirpath) / fn


def _remap_path(value: str, old: str, new: str) -> str:
    """Remap only when `old` is a real path prefix of `value` at a separator boundary.

    Prevents the substring-corruption class of bug, e.g. old=/Users/ann new=/Users/bob must
    NOT touch /Users/ann2/shared (different user) — only /Users/ann or /Users/ann/... is remapped.
    """
    if not old or not value:
        return value
    if value == old:
        return new
    for sep in ("/", "\\"):
        if value.startswith(old + sep):
            return new + value[len(old):]
    return value


def _copy_jsonl_remapped(src: Path, dst: Path, old_home: str, new_home: str) -> int:
    """Copy a session, rewriting ONLY known path fields (cwd) whose value is under old_home
    at a path boundary. Conversation text, code snippets, and unrelated paths are never touched.

    Each line is parsed as JSON and only re-serialized when a path field actually changed;
    non-JSON lines are passed through verbatim. Returns the number of fields changed.
    """
    path_fields = ("cwd",)
    changed = 0
    with open(src, "r", encoding="utf-8", errors="ignore") as fin, \
         open(dst, "w", encoding="utf-8") as fout:
        for line in fin:
            stripped = line.strip()
            if stripped:
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    fout.write(line)
                    continue
                if isinstance(obj, dict):
                    line_changed = False
                    for field in path_fields:
                        v = obj.get(field)
                        if isinstance(v, str):
                            nv = _remap_path(v, old_home, new_home)
                            if nv != v:
                                obj[field] = nv
                                changed += 1
                                line_changed = True
                    if line_changed:
                        fout.write(json.dumps(obj, ensure_ascii=False) + "\n")
                    else:
                        fout.write(line)
                    continue
            fout.write(line)
    return changed


# ----------------------------------------------------------------------------
# status
# ----------------------------------------------------------------------------
def scheduler_installed() -> Optional[str]:
    sysname = platform.system()
    try:
        if sysname == "Darwin":
            plist = HOME / "Library" / "LaunchAgents" / f"{SCHED_LABEL}.plist"
            return str(plist) if plist.exists() else None
        if sysname == "Linux":
            out = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
            return "cron" if SCHED_LABEL in out.stdout else None
        if sysname == "Windows":
            out = subprocess.run(["schtasks", "/query", "/tn", SCHED_LABEL],
                                 capture_output=True, text=True)
            return "schtasks" if out.returncode == 0 else None
    except (OSError, FileNotFoundError):
        return None
    return None


def cmd_status(args: argparse.Namespace) -> int:
    exists = "exists" if CLAUDE_DIR.is_dir() else "missing"
    print(f"Claude dir     : {CLAUDE_DIR}  ({exists})")
    print(f"Vault dir      : {VAULT_DIR}")
    snaps = sorted(SNAP_DIR.glob("claude-vault-*.tar.*"),
                   key=lambda p: p.stat().st_mtime, reverse=True) if SNAP_DIR.is_dir() else []
    total = sum(p.stat().st_size for p in snaps)
    print(f"Snapshots      : {len(snaps)}  total {human_size(total)}")
    if snaps:
        newest = snaps[0]
        age_h = (time.time() - newest.stat().st_mtime) / 3600
        print(f"Latest snapshot: {newest.name}  ({human_size(newest.stat().st_size)}, {age_h:.1f}h ago)")
    sched = scheduler_installed()
    sched_txt = ("installed -> " + sched) if sched else \
        "not installed (run `schedule` to enable)"
    print(f"Auto-backup    : {sched_txt}")
    if CLAUDE_DIR.is_dir():
        proj = CLAUDE_DIR / "projects"
        nproj = sum(1 for _ in proj.iterdir()) if proj.is_dir() else 0
        nsess = sum(1 for _ in iter_session_files(proj))
        print(f"Sessions       : {nsess} conversations across {nproj} project dirs")
    return 0


# ----------------------------------------------------------------------------
# schedule — daily auto-backup
# ----------------------------------------------------------------------------
def cmd_schedule(args: argparse.Namespace) -> int:
    sysname = platform.system()
    try:
        hh, mm = (int(x) for x in args.time.split(":"))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError
    except (ValueError, TypeError):
        log(f"Invalid --time '{args.time}', expected HH:MM (00:00-23:59).")
        return 1
    py = sys.executable
    script = str(Path(__file__).resolve())

    if args.uninstall:
        if sysname == "Darwin":
            plist = HOME / "Library" / "LaunchAgents" / f"{SCHED_LABEL}.plist"
            subprocess.run(["launchctl", "unload", str(plist)], check=False)
            plist.unlink(missing_ok=True)
            log("Uninstalled launchd auto-backup.")
        elif sysname == "Linux":
            cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
            kept = "".join(l for l in cur.splitlines(keepends=True) if SCHED_LABEL not in l)
            subprocess.run(["crontab", "-"], input=kept, text=True)
            log("Removed auto-backup from crontab.")
        else:
            print(f"On Windows, delete the task manually: schtasks /delete /tn {SCHED_LABEL} /f")
        return 0

    if sysname == "Darwin":
        plist_dir = HOME / "Library" / "LaunchAgents"
        plist_dir.mkdir(parents=True, exist_ok=True)
        plist = plist_dir / f"{SCHED_LABEL}.plist"
        plist.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{SCHED_LABEL}</string>
  <key>ProgramArguments</key>
  <array><string>{py}</string><string>{script}</string><string>backup</string></array>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>{hh}</integer><key>Minute</key><integer>{mm}</integer></dict>
  <key>StandardOutPath</key><string>{LOG_FILE}</string>
  <key>StandardErrorPath</key><string>{LOG_FILE}</string>
</dict></plist>
""", encoding="utf-8")
        subprocess.run(["launchctl", "unload", str(plist)], check=False)
        subprocess.run(["launchctl", "load", str(plist)], check=False)
        log(f"Installed launchd auto-backup, daily at {args.time}: {plist}")
    elif sysname == "Linux":
        cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
        cur = "".join(l for l in cur.splitlines(keepends=True) if SCHED_LABEL not in l)
        cron_line = f'{mm} {hh} * * * "{py}" "{script}" backup  # {SCHED_LABEL}\n'
        subprocess.run(["crontab", "-"], input=cur + cron_line, text=True)
        log(f"Wrote crontab entry, daily auto-backup at {args.time}.")
    else:
        print("On Windows, run in an elevated PowerShell (daily auto-backup):")
        print(f'  schtasks /create /tn {SCHED_LABEL} /tr "\\"{py}\\" \\"{script}\\" backup" '
              f"/sc daily /st {args.time}")
    return 0


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vault.py",
        description="Back up / recover Claude Code account data and re-home sessions "
                      "(cross-platform, stdlib only).",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("backup", help="snapshot ~/.claude")
    b.add_argument("--keep", type=int, default=14,
                   help="rolling snapshots to keep (default 14)")
    b.add_argument("--gzip", action="store_true",
                   help="force gzip (default uses zstd if available)")
    b.add_argument("--include-credentials", action="store_true",
                   help="only for same-account same-user machine moves: include .credentials.json")
    b.set_defaults(func=cmd_backup)

    r = sub.add_parser("restore",
                       help="restore from a snapshot (dry-run + new-login protection by default)")
    r.add_argument("archive", nargs="?", default="latest",
                   help="archive path, or 'latest' (newest in the vault)")
    r.add_argument("--apply", action="store_true",
                   help="actually perform it (default only prints a dry-run plan)")
    r.add_argument("--mode", choices=["content", "full"], default="content",
                   help="content=add content without touching existing settings (default); "
                          "full=overwrite everything")
    r.add_argument("--overwrite", action="store_true",
                   help="in content mode, also overwrite existing config files")
    r.add_argument("--no-safety", action="store_true",
                   help="skip the pre-restore snapshot")
    r.add_argument("--no-remap", action="store_true",
                   help="do not remap the home path")
    r.add_argument("--old-home", help="old machine home prefix, e.g. /Users/old")
    r.add_argument("--new-home", help="new machine home prefix (default: current HOME)")
    r.set_defaults(func=cmd_restore)

    h = sub.add_parser("rehome",
                       help="re-file mislocated sessions by their real cwd (dry-run by default)")
    h.add_argument("--apply", action="store_true",
                   help="actually move files (default dry-run only)")
    h.set_defaults(func=cmd_rehome)

    s = sub.add_parser("status", help="show snapshot & auto-backup status")
    s.set_defaults(func=cmd_status)

    sc = sub.add_parser("schedule", help="install/remove daily auto-backup")
    sc.add_argument("--time", default="03:00",
                    help="daily run time HH:MM (default 03:00)")
    sc.add_argument("--uninstall", action="store_true",
                    help="remove the auto-backup")
    sc.set_defaults(func=cmd_schedule)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        log("Interrupted.")
        return 130
    except Exception as exc:  # noqa: BLE001
        log(f"Error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
