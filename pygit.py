#!/usr/bin/env python3
"""
Build Your Own Git — pygit
A minimal Git implementation in Python.

Implements the core Git object model and plumbing commands:
  pygit init             — initialize a .pygit repository
  pygit hash-object      — hash a file and store as blob
  pygit cat-file         — display object type/size/content
  pygit write-tree       — write working tree as tree object
  pygit read-tree        — read tree into index
  pygit commit-tree      — create a commit object
  pygit commit           — high-level commit (add all + commit)
  pygit log              — show commit history
  pygit checkout         — restore files from a commit
  pygit status           — show changed/untracked files
  pygit diff             — show unstaged differences
  pygit branch           — list or create branches
  pygit add              — stage files (index)
  pygit ls-files         — list indexed files

Object model:
  blob    — raw file content
  tree    — directory listing (name, mode, sha1)
  commit  — tree + parent + author + message

Storage: .pygit/objects/<xx>/<38-hex> (zlib-compressed)
         .pygit/refs/heads/<branch>
         .pygit/HEAD
         .pygit/index  (staging area)
"""

import os
import sys
import zlib
import hashlib
import struct
import time
import difflib
from pathlib import Path
from typing import List, Optional, Tuple


# ══════════════════════════════════════════════════════════════════
# REPO PATHS
# ══════════════════════════════════════════════════════════════════

def find_repo_root(path=".") -> Optional[Path]:
    p = Path(path).resolve()
    while True:
        if (p / ".pygit").is_dir():
            return p
        parent = p.parent
        if parent == p:
            return None
        p = parent


def pygit_dir(root: Path = None) -> Path:
    root = root or find_repo_root()
    if not root:
        raise RuntimeError("Not a pygit repository (no .pygit directory)")
    return root / ".pygit"


# ══════════════════════════════════════════════════════════════════
# OBJECT STORE
# ══════════════════════════════════════════════════════════════════

def hash_object(data: bytes, obj_type: str = "blob", write: bool = True) -> str:
    """Hash bytes as a git object, optionally write to store. Returns SHA1."""
    header  = f"{obj_type} {len(data)}\x00".encode()
    full    = header + data
    sha1    = hashlib.sha1(full).hexdigest()

    if write:
        gd   = pygit_dir()
        path = gd / "objects" / sha1[:2] / sha1[2:]
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(zlib.compress(full))
    return sha1


def read_object(sha1: str) -> Tuple[str, bytes]:
    """Read object from store. Returns (type, data)."""
    gd   = pygit_dir()
    path = gd / "objects" / sha1[:2] / sha1[2:]
    raw  = zlib.decompress(path.read_bytes())
    null = raw.index(b"\x00")
    header = raw[:null].decode()
    obj_type, _ = header.split(" ", 1)
    data = raw[null + 1:]
    return obj_type, data


# ══════════════════════════════════════════════════════════════════
# INDEX (STAGING AREA)
# ══════════════════════════════════════════════════════════════════

import json

class IndexEntry:
    __slots__ = ("ctime", "mtime", "dev", "ino", "mode", "uid", "gid",
                 "size", "sha1", "flags", "path")

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)

    def to_dict(self):
        return {s: getattr(self, s) for s in self.__slots__}

    @classmethod
    def from_dict(cls, d):
        return cls(**d)


def read_index() -> List[IndexEntry]:
    """Read index from JSON-based .pygit/index file."""
    path = pygit_dir() / "index"
    if not path.exists():
        return []
    records = json.loads(path.read_text())
    return [IndexEntry.from_dict(r) for r in records]


def write_index(entries: List[IndexEntry]):
    """Write index entries to .pygit/index as JSON."""
    (pygit_dir() / "index").write_text(
        json.dumps([e.to_dict() for e in entries], indent=2)
    )


def add_to_index(filepath: str):
    """Hash and add a file to the index."""
    root = find_repo_root()
    fp   = Path(filepath).resolve()
    rel  = fp.relative_to(root).as_posix()
    data = fp.read_bytes()
    sha1 = hash_object(data, "blob", write=True)

    stat = fp.stat()
    new_entry = IndexEntry(
        ctime=int(stat.st_ctime), mtime=int(stat.st_mtime),
        dev=stat.st_dev, ino=stat.st_ino & 0xFFFFFFFF,
        mode=0o100644, uid=stat.st_uid, gid=stat.st_gid,
        size=stat.st_size, sha1=sha1, flags=0, path=rel,
    )

    entries = [e for e in read_index() if e.path != rel]
    entries.append(new_entry)
    entries.sort(key=lambda e: e.path)
    write_index(entries)
    return sha1


# ══════════════════════════════════════════════════════════════════
# TREE OBJECTS
# ══════════════════════════════════════════════════════════════════

def write_tree_from_index() -> str:
    """Build a tree object from the current index."""
    entries = read_index()
    # Nested tree support: group by top directory
    # For simplicity, write a flat tree with all index entries
    tree_data = b""
    for e in entries:
        mode = f"{e.mode:o}".encode()
        name = e.path.encode("utf-8")
        sha1 = bytes.fromhex(e.sha1)
        tree_data += mode + b" " + name + b"\x00" + sha1
    return hash_object(tree_data, "tree", write=True)


def read_tree(sha1: str) -> List[Tuple[str, str, str]]:
    """Return list of (mode, name, sha1) for a tree object."""
    _, data = read_object(sha1)
    entries = []
    i = 0
    while i < len(data):
        space = data.index(b" ", i)
        mode  = data[i:space].decode()
        null  = data.index(b"\x00", space)
        name  = data[space+1:null].decode("utf-8", errors="replace")
        sha1_bytes = data[null+1:null+21]
        entries.append((mode, name, sha1_bytes.hex()))
        i = null + 21
    return entries


# ══════════════════════════════════════════════════════════════════
# COMMIT OBJECTS
# ══════════════════════════════════════════════════════════════════

def commit_tree(tree_sha1: str, message: str,
                parent_sha1: Optional[str] = None,
                author: str = "pygit User <user@pygit.dev>") -> str:
    """Create a commit object."""
    ts   = int(time.time())
    tz   = "+0000"
    body = f"tree {tree_sha1}\n"
    if parent_sha1:
        body += f"parent {parent_sha1}\n"
    body += f"author {author} {ts} {tz}\n"
    body += f"committer {author} {ts} {tz}\n"
    body += f"\n{message}\n"
    return hash_object(body.encode(), "commit", write=True)


def parse_commit(sha1: str) -> dict:
    """Parse a commit object into a dict."""
    _, data = read_object(sha1)
    text = data.decode("utf-8", errors="replace")
    lines, _, msg = text.partition("\n\n")
    fields = {}
    for line in lines.splitlines():
        key, _, val = line.partition(" ")
        fields.setdefault(key, []).append(val)
    fields["message"] = msg.strip()
    fields["sha1"]    = sha1
    return fields


# ══════════════════════════════════════════════════════════════════
# REFS & HEAD
# ══════════════════════════════════════════════════════════════════

def read_head() -> str:
    """Return the ref path that HEAD points to (e.g. refs/heads/main)."""
    head = (pygit_dir() / "HEAD").read_text().strip()
    if head.startswith("ref: "):
        return head[5:]
    return head  # detached HEAD


def resolve_ref(ref: str) -> Optional[str]:
    """Follow a ref to its SHA1."""
    gd   = pygit_dir()
    path = gd / ref
    if path.exists():
        val = path.read_text().strip()
        if len(val) == 40:
            return val
        if val.startswith("ref: "):
            return resolve_ref(val[5:])
    return None


def get_head_sha1() -> Optional[str]:
    return resolve_ref(read_head())


def update_ref(ref: str, sha1: str):
    gd   = pygit_dir()
    path = gd / ref
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(sha1 + "\n")


# ══════════════════════════════════════════════════════════════════
# HIGH-LEVEL COMMANDS
# ══════════════════════════════════════════════════════════════════

def cmd_init(path="."):
    root = Path(path).resolve()
    gd   = root / ".pygit"
    for d in ["objects", "refs/heads", "refs/tags"]:
        (gd / d).mkdir(parents=True, exist_ok=True)
    (gd / "HEAD").write_text("ref: refs/heads/main\n")
    (gd / "description").write_text("Unnamed pygit repository\n")
    (gd / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    print(f"Initialized empty pygit repository in {gd}")


def cmd_hash_object(filepath: str, write: bool = True) -> str:
    data = Path(filepath).read_bytes()
    sha1 = hash_object(data, "blob", write=write)
    print(sha1)
    return sha1


def cmd_cat_file(sha1: str, flag: str = "-p"):
    obj_type, data = read_object(sha1)
    if flag == "-t":
        print(obj_type)
    elif flag == "-s":
        print(len(data))
    else:
        if obj_type in ("blob", "commit"):
            sys.stdout.buffer.write(data)
        elif obj_type == "tree":
            for mode, name, child_sha1 in read_tree(sha1):
                child_type, _ = read_object(child_sha1)
                print(f"{mode} {child_type} {child_sha1}\t{name}")


def cmd_add(paths: List[str]):
    for p in paths:
        fp = Path(p)
        if fp.is_dir():
            for f in fp.rglob("*"):
                if f.is_file() and ".pygit" not in f.parts:
                    sha1 = add_to_index(str(f))
                    print(f"  staged {f.relative_to(find_repo_root())} ({sha1[:7]})")
        elif fp.is_file():
            sha1 = add_to_index(p)
            print(f"  staged {p} ({sha1[:7]})")
        else:
            print(f"  error: {p}: no such file or directory")


def cmd_commit(message: str):
    tree_sha1 = write_tree_from_index()
    parent    = get_head_sha1()
    sha1      = commit_tree(tree_sha1, message, parent)
    ref       = read_head()
    update_ref(ref, sha1)
    short = sha1[:7]
    branch = ref.split("/")[-1]
    print(f"[{branch} {short}] {message}")
    return sha1


def cmd_log(n: int = 10):
    sha1 = get_head_sha1()
    if not sha1:
        print("No commits yet.")
        return
    count = 0
    while sha1 and count < n:
        commit = parse_commit(sha1)
        author  = commit.get("author", ["unknown"])[0]
        ts_str  = author.split(" ")[-2] if len(author.split()) >= 2 else ""
        print(f"\033[33mcommit {sha1}\033[0m")
        print(f"Author: {' '.join(author.split()[:-2])}")
        if ts_str.isdigit():
            import datetime
            dt = datetime.datetime.fromtimestamp(int(ts_str))
            print(f"Date:   {dt.strftime('%a %b %d %H:%M:%S %Y')}")
        print(f"\n    {commit['message']}\n")
        sha1  = commit.get("parent", [None])[0]
        count += 1


def cmd_checkout(sha1_or_ref: str):
    """Restore all files from a commit into the working directory."""
    # Resolve ref
    sha1 = resolve_ref(f"refs/heads/{sha1_or_ref}")
    if not sha1:
        sha1 = sha1_or_ref

    commit   = parse_commit(sha1)
    tree_sha1 = commit.get("tree", [None])[0]
    root      = find_repo_root()

    entries = read_tree(tree_sha1)
    for mode, name, blob_sha1 in entries:
        _, data = read_object(blob_sha1)
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    print(f"HEAD is now at {sha1[:7]}")


def cmd_status():
    root    = find_repo_root()
    entries = {e.path: e for e in read_index()}

    all_files = set()
    for f in root.rglob("*"):
        if f.is_file() and ".pygit" not in f.parts:
            rel = f.relative_to(root).as_posix()
            all_files.add(rel)

    staged   = sorted(entries.keys())
    modified = []
    deleted  = []
    untracked = sorted(all_files - set(entries.keys()))

    for path, entry in entries.items():
        fp = root / path
        if not fp.exists():
            deleted.append(path)
        else:
            current_sha1 = hash_object(fp.read_bytes(), "blob", write=False)
            if current_sha1 != entry.sha1:
                modified.append(path)

    if modified:
        print("Changes not staged for commit:")
        for p in modified:
            print(f"\tmodified: {p}")
    if deleted:
        print("Deleted:")
        for p in deleted:
            print(f"\tdeleted: {p}")
    if untracked:
        print("Untracked files:")
        for p in untracked:
            print(f"\t{p}")
    if not (modified or deleted or untracked):
        print("Nothing to commit, working tree clean")


def cmd_diff():
    root    = find_repo_root()
    entries = {e.path: e for e in read_index()}
    for path, entry in sorted(entries.items()):
        fp = root / path
        if not fp.exists():
            continue
        current  = fp.read_bytes()
        c_sha1   = hash_object(current, "blob", write=False)
        if c_sha1 == entry.sha1:
            continue
        _, old_data = read_object(entry.sha1)
        old_lines = old_data.decode("utf-8", errors="replace").splitlines(keepends=True)
        new_lines = current.decode("utf-8", errors="replace").splitlines(keepends=True)
        diff = difflib.unified_diff(old_lines, new_lines,
                                    fromfile=f"a/{path}", tofile=f"b/{path}")
        for line in diff:
            print(line, end="")


def cmd_branch(name: str = None):
    gd = pygit_dir()
    heads = gd / "refs" / "heads"
    if name is None:
        current = read_head().split("/")[-1]
        for b in sorted(heads.iterdir()):
            prefix = "* " if b.name == current else "  "
            print(f"{prefix}{b.name}")
    else:
        sha1 = get_head_sha1()
        if not sha1:
            print("Cannot create branch without commits")
            return
        update_ref(f"refs/heads/{name}", sha1)
        print(f"Created branch '{name}'")


def cmd_ls_files():
    for e in read_index():
        print(f"{e.mode:o} {e.sha1} {e.path}")


# ══════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════

def main():
    args = sys.argv[1:]
    if not args:
        print("Usage: pygit <command> [args]")
        print("Commands: init, add, commit, log, status, diff, branch, checkout")
        print("          hash-object, cat-file, ls-files, write-tree")
        return

    cmd = args[0]
    rest = args[1:]

    try:
        if cmd == "init":
            cmd_init(rest[0] if rest else ".")
        elif cmd == "hash-object":
            write = "-w" in rest
            files = [a for a in rest if not a.startswith("-")]
            for f in files: cmd_hash_object(f, write)
        elif cmd == "cat-file":
            flag = rest[0] if rest else "-p"
            sha1 = rest[1] if len(rest) > 1 else rest[0]
            cmd_cat_file(sha1, flag)
        elif cmd == "add":
            cmd_add(rest if rest else ["."])
        elif cmd in ("commit", "ci"):
            msg = " ".join(rest) if rest else "update"
            if "-m" in rest:
                idx = rest.index("-m")
                msg = rest[idx+1] if idx+1 < len(rest) else "update"
            cmd_commit(msg)
        elif cmd == "log":
            n = int(rest[0]) if rest else 10
            cmd_log(n)
        elif cmd == "status":
            cmd_status()
        elif cmd == "diff":
            cmd_diff()
        elif cmd == "branch":
            cmd_branch(rest[0] if rest else None)
        elif cmd == "checkout":
            cmd_checkout(rest[0])
        elif cmd == "ls-files":
            cmd_ls_files()
        elif cmd == "write-tree":
            sha1 = write_tree_from_index()
            print(sha1)
        else:
            print(f"pygit: unknown command '{cmd}'")
    except RuntimeError as e:
        print(f"pygit: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
