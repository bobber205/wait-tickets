#!/usr/bin/env python3
"""wait-tickets: per-repo git-native tickets + unified cross-repo board for wait-projects.

Each repo has:
  tickets/config.json         prefix, name, accent, repo_url, docs
  tickets/order.txt           the repo's work queue (one open ID per line, top is next)
  tickets/features/<slug>.md  ongoing features
  tickets/<PREFIX>-###-*.md   tasks (belong to a feature) and bugs (general bug list)

Standard library only.

Commands:
  list    [--all] [--repo R] [--feature F] [--type task|bug]
  active  [--prs]                                       show everything in flight across all repos
  next    [--repo R] [--type task|bug] [--json] [--offline]
  new     task --feature F --title T --model M [--touches ...] [--top] [--by WHO] [--repo R]
  new     bug  --title T --model M [--touches ...] [--top] [--by WHO] [--repo R]
  feature --title T [--slug S] [--by WHO] [--repo R]
  top     ID [--repo R]
  move    ID POSITION [--repo R]
  claim   ID --by WHO [--repo R]
  done    ID --by WHO [--pr URL] [--note TEXT] [--repo R]
  set     ID key=value [key=value ...] [--repo R]
  log     ID --by WHO MESSAGE [--repo R]
  prune   [--repo R]
  lint    [--all] [--repo R]
  init    --prefix P --name N [--accent C] [--repo-url U] [--repo R]
  board   [--out PATH] [--prs] [--repo R]               write the combined HTML task board
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path

DEFAULT_WORKSPACE = Path(os.environ.get("WAIT_PROJECTS_ROOT", str(Path.home() / "personal" / "wait-projects")))

TYPES = ["task", "bug"]
STATUSES = ["todo", "in-progress", "blocked", "done", "dropped"]
OPEN = {"todo", "in-progress", "blocked"}
FEATURE_STATUSES = ["active", "parked"]
ITEM_FIELDS = [
    "id", "type", "title", "feature", "parent", "status", "model", "touches",
    "owner", "branch", "pr", "blocked_on", "created", "updated",
]
FEATURE_FIELDS = ["id", "title", "status", "created", "updated"]
LISTS = {"touches"}

MODELS = [
    # Gemini (Antigravity) — Neon capped at Low (or Medium if really needed); prefer Helium over Hydrogen (up to Medium)
    "Gemini 4 Neon (Low)",
    "Gemini 4 Neon (Medium)",
    "Gemini 4 Helium (Low)",
    "Gemini 4 Helium (Medium)",
    "Gemini 4 Hydrogen (Low)",
    "Gemini 4 Hydrogen (Medium)",
    "Orchestrator",
    # Claude / Fable
    "Fable 5.2",
    "Fable 5.1",
    "Opus 5.5",
    "Sonnet 5.5",
    "Haiku 5.5",
]

ITEM_BODY = """
## Why


## What


## Acceptance criteria
- [ ] 

## Verification


## Notes


## Log
"""

FEATURE_BODY = """
## Goal


## Scope


## Notes
"""

ORDER_HEADER = """# The work queue. One open task or bug id per line; the top line is what gets done next.
# Reorder with `wait-tickets top ID` or `wait-tickets move ID POSITION`, or edit this file by hand.
"""


def today() -> str:
    return dt.date.today().isoformat()


def blank(key: str):
    return [] if key in LISTS else ""


def dump(value) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(str(v) for v in value) + "]"
    s = str(value)
    if s and (re.search(r'[:#\[\]{},"]', s) or s != s.strip()):
        return json.dumps(s, ensure_ascii=False)
    return s


def load(key: str, raw: str):
    raw = raw.strip()
    if key in LISTS:
        inner = raw.strip("[]").strip()
        return [x.strip().strip('"') for x in inner.split(",") if x.strip()]
    if raw.startswith('"'):
        return json.loads(raw)
    return raw


def slugify(text: str, limit: int = 48) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].rstrip("-")


class Doc:
    def __init__(self, path: Path, meta: dict, body: str, fields: list[str], root: Path):
        self.path, self.meta, self.body, self.fields, self.root = path, meta, body, fields, root

    def get(self, key: str):
        return self.meta.get(key, blank(key))

    @property
    def id(self) -> str:
        return self.get("id")

    def section(self, name: str) -> str:
        m = re.search(rf"^## {re.escape(name)}[ \t]*\n(.*?)(?=^## |\Z)", self.body, re.S | re.M)
        return m.group(1).strip() if m else ""

    def log(self, by: str, message: str) -> None:
        line = f"- {today()} ({by}) {message}"
        if re.search(r"^## Log[ \t]*$", self.body, re.M):
            self.body = self.body.rstrip("\n") + "\n" + line + "\n"
        else:
            self.body = self.body.rstrip("\n") + "\n\n## Log\n" + line + "\n"

    def save(self) -> None:
        self.meta["updated"] = today()
        head = ["---"] + [f"{k}: {dump(self.get(k))}".rstrip() for k in self.fields] + ["---"]
        self.path.write_text("\n".join(head) + "\n" + self.body.lstrip("\n").rstrip("\n") + "\n")


def parse_doc(path: Path, fields: list[str], root: Path) -> Doc:
    text = path.read_text()
    if not text.startswith("---\n") or "\n---\n" not in text[3:]:
        raise ValueError(f"{path.relative_to(root)}: missing the --- front matter block")
    end = text.index("\n---\n", 3)
    meta = {}
    for line in text[4:end].splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, _, raw = line.partition(":")
            meta[key.strip()] = load(key.strip(), raw)
    return Doc(path, meta, text[end + 5:], fields, root)


class Repo:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.tickets_dir = self.root / "tickets"
        self.features_dir = self.tickets_dir / "features"
        self.order_file = self.tickets_dir / "order.txt"
        self.config_file = self.tickets_dir / "config.json"

    @property
    def slug(self) -> str:
        return self.root.name

    def config(self) -> dict:
        if not self.config_file.exists():
            sys.exit(f"{self.root}: missing tickets/config.json (run `wait-tickets init` first)")
        return json.loads(self.config_file.read_text())

    def blob(self, rel_path: str, ref: str = "main") -> str:
        url = self.config().get("repo_url", "").rstrip("/")
        if not url:
            return f"file://{self.root / rel_path}"
        return f"{url}/blob/{urllib.parse.quote(ref, safe='/')}/{rel_path}"

    def items(self) -> list[Doc]:
        if not self.tickets_dir.exists():
            return []
        return [parse_doc(p, ITEM_FIELDS, self.root) for p in sorted(self.tickets_dir.glob("*.md")) if p.name != "README.md"]

    def features(self) -> list[Doc]:
        if not self.features_dir.exists():
            return []
        return [parse_doc(p, FEATURE_FIELDS, self.root) for p in sorted(self.features_dir.glob("*.md"))]

    def read_order(self) -> list[str]:
        if not self.order_file.exists():
            return []
        return [ln.strip() for ln in self.order_file.read_text().splitlines() if ln.strip() and not ln.startswith("#")]

    def write_order(self, ids: list[str]) -> None:
        seen, out = set(), []
        for i in ids:
            if i not in seen:
                seen.add(i)
                out.append(i)
        self.order_file.write_text(ORDER_HEADER + "".join(f"{i}\n" for i in out))

    def find(self, tid: str) -> Doc:
        for t in self.items():
            if t.id == tid:
                return t
        sys.exit(f"no task or bug {tid} in {self.slug}")

    def queue(self) -> list[Doc]:
        by_id = {t.id: t for t in self.items()}
        ordered = [by_id[i] for i in self.read_order() if i in by_id and by_id[i].get("status") in OPEN]
        rest = sorted((t for t in by_id.values() if t.get("status") in OPEN and t not in ordered), key=lambda t: t.id)
        return ordered + rest

    def current_branch(self) -> str:
        return subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=self.root, capture_output=True, text=True,
        ).stdout.strip()

    def local_ticket_branches(self) -> dict[str, dict]:
        out = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/ticket/*"],
            cwd=self.root, capture_output=True, text=True,
        )
        found = {}
        for line in out.stdout.splitlines():
            m = re.match(r"ticket/([A-Z]+-\d+)", line.strip())
            if m:
                found[m.group(1)] = {"branch": line.strip(), "local": True}
        return found

    def open_prs(self) -> dict | None:
        if not shutil.which("gh"):
            return None
        try:
            out = subprocess.run(
                ["gh", "pr", "list", "--state", "open", "--limit", "100", "--json", "number,url,headRefName"],
                cwd=self.root, capture_output=True, text=True, timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if out.returncode != 0:
            return None
        prs = {}
        for pr in json.loads(out.stdout or "[]"):
            m = re.match(r"ticket/([A-Z]+-\d+)", pr.get("headRefName", ""))
            if m:
                prs[m.group(1)] = pr
        return prs

    def in_flight(self, remote: bool = True) -> dict | None:
        taken = self.local_ticket_branches()
        if not remote:
            return taken
        try:
            out = subprocess.run(
                ["git", "ls-remote", "--heads", "origin", "ticket/*"],
                cwd=self.root, capture_output=True, text=True, timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if out.returncode != 0:
            return None
        for line in out.stdout.splitlines():
            m = re.search(r"refs/heads/(ticket/([A-Z]+-\d+)\S*)", line)
            if m:
                taken.setdefault(m.group(2), {})["branch"] = m.group(1)
        for tid, pr in (self.open_prs() or {}).items():
            taken.setdefault(tid, {}).update(pr)
        return taken

    def ticket_names(self) -> set[str]:
        names = {p.name for p in self.tickets_dir.glob("*.md")}
        git = lambda *a: subprocess.run(["git", *a], cwd=self.root, capture_output=True, text=True, timeout=30)
        try:
            git("fetch", "--quiet", "--prune", "origin")
            refs = git("for-each-ref", "--format=%(refname)", "refs/remotes/origin").stdout.split()
            for ref in refs:
                names.update(Path(n).name for n in git("ls-tree", "--name-only", ref, "tickets/").stdout.split())
        except (OSError, subprocess.TimeoutExpired):
            pass
        return names


def overlaps(a: list[str], b: list[str]) -> bool:
    for x in a:
        for y in b:
            x2, y2 = x.rstrip("/") + "/", y.rstrip("/") + "/"
            if x2.startswith(y2) or y2.startswith(x2):
                return True
    return False


def startable(q: list[Doc], taken: dict) -> list[Doc]:
    busy = [p for t in q if t.get("status") == "in-progress" or t.id in taken for p in t.get("touches")]
    return [
        t for t in q
        if t.get("status") == "todo" and t.id not in taken and t.get("touches")
        and not overlaps(t.get("touches"), busy)
    ]


def resolve_repo(repo_arg: str | None, workspace: Path) -> Repo:
    if repo_arg:
        p = Path(repo_arg)
        if p.exists():
            return Repo(p)
        cand = workspace / repo_arg
        if cand.exists():
            return Repo(cand)
        sys.exit(f"repo not found: {repo_arg}")
    cur = Path.cwd().resolve()
    for d in [cur, *cur.parents]:
        if (d / "tickets" / "config.json").exists():
            return Repo(d)
    for d in [cur, *cur.parents]:
        if (d / ".git").exists():
            return Repo(d)
    sys.exit("not inside a git repo with tickets/config.json; pass --repo <name|path>")


def discover_repos(workspace: Path) -> list[Repo]:
    repos = []
    if not workspace.exists():
        return repos
    for d in sorted(workspace.iterdir()):
        if d.is_dir() and (d / "tickets" / "config.json").exists():
            repos.append(Repo(d))
    return repos


def guess_repo_url(root: Path) -> str:
    out = subprocess.run(["git", "remote", "get-url", "origin"], cwd=root, capture_output=True, text=True)
    url = out.stdout.strip()
    if url.endswith(".git"):
        url = url[:-4]
    if url.startswith("git@github.com:"):
        url = "https://github.com/" + url[len("git@github.com:"):]
    return url


# ---------------------------------------------------------------- commands

def cmd_init(args) -> int:
    repo = resolve_repo(args.repo, args.workspace)
    repo.tickets_dir.mkdir(parents=True, exist_ok=True)
    repo.features_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "prefix": args.prefix.upper(),
        "name": args.name,
        "accent": args.accent,
        "repo_url": args.repo_url or guess_repo_url(repo.root),
        "docs": args.docs or [],
    }
    repo.config_file.write_text(json.dumps(cfg, indent=2) + "\n")
    if not repo.order_file.exists():
        repo.write_order([])
    print(f"initialized {repo.tickets_dir}")
    return 0


def cmd_list(args) -> int:
    if args.all:
        repos = discover_repos(args.workspace)
        for repo in repos:
            q = repo.queue()
            for n, t in enumerate(q, 1):
                if args.feature and t.get("feature") != args.feature:
                    continue
                if args.type and t.get("type") != args.type:
                    continue
                group = t.get("feature") or "bug"
                par = f" (↳ {t.get('parent')})" if t.get("parent") else ""
                print(f"{repo.slug:16} #{n:<3} {t.id:8} {t.get('status'):11} {group:18} {t.get('model') or '?':18} {t.get('title')}{par}")
        return 0
    repo = resolve_repo(args.repo, args.workspace)
    for n, t in enumerate(repo.queue(), 1):
        if args.feature and t.get("feature") != args.feature:
            continue
        if args.type and t.get("type") != args.type:
            continue
        group = t.get("feature") or "bug"
        par = f" (↳ {t.get('parent')})" if t.get("parent") else ""
        print(f"#{n:<3} {t.id:8} {t.get('status'):11} {group:20} {t.get('model') or '?':18} {t.get('title')}{par}")
    return 0


def cmd_active(args) -> int:
    repos = discover_repos(args.workspace)
    found_any = False
    for repo in repos:
        taken = repo.in_flight(remote=args.prs) or {}
        for t in repo.queue():
            info = taken.get(t.id, {})
            if t.get("status") in ("in-progress", "blocked") or t.id in taken:
                found_any = True
                extra = info.get("url") or info.get("branch") or t.get("branch") or ""
                owner = t.get("owner") or ""
                print(f"{repo.slug:16} {t.id:8} {t.get('status'):11} {owner:16} {t.get('title')}  {extra}".rstrip())
    if not found_any:
        print("Nothing currently in flight across wait-projects.")
    return 0


def cmd_next(args) -> int:
    repo = resolve_repo(args.repo, args.workspace)
    taken = repo.in_flight(remote=not args.offline)
    if taken is None:
        print("Couldn't reach origin to check in-flight items. Pass --offline to pick anyway.", file=sys.stderr)
        return 2
    q = repo.queue()
    pos = {t.id: n for n, t in enumerate(q, 1)}
    for t in startable(q, taken):
        n = pos[t.id]
        if args.type and t.get("type") != args.type:
            continue
        if args.json:
            print(json.dumps({"repo": repo.slug, "position": n, "path": str(t.path.relative_to(repo.root)), **t.meta}))
        else:
            print(f"#{n} {t.id}  {t.path.relative_to(repo.root)}  model: {t.get('model') or 'unset'}  {t.get('title')}")
        return 0
    print("Nothing in the queue can be started.")
    return 3


def cmd_new(args) -> int:
    repo = resolve_repo(args.repo, args.workspace)
    cfg = repo.config()
    parent_doc = repo.find(args.parent) if args.parent else None
    feature = args.feature or (parent_doc.get("feature") if parent_doc and args.kind == "task" else "")
    if args.kind == "task":
        if not feature:
            sys.exit("a task needs --feature (or --parent of a task)")
        if not any(f.id == feature for f in repo.features()):
            sys.exit(f"no feature {feature} in {repo.slug}; start one with `wait-tickets feature`")
    touches = load("touches", f"[{args.touches}]") if args.touches else []
    prefix = cfg["prefix"]
    nums = [int(m.group(1)) for name in repo.ticket_names() if (m := re.match(rf"{prefix}-(\d+)", name))]
    tid = f"{prefix}-{(max(nums) + 1 if nums else 1):03d}"
    meta = {k: blank(k) for k in ITEM_FIELDS}
    meta.update(
        id=tid, type=args.kind, title=args.title,
        feature=feature if args.kind == "task" else "",
        parent=parent_doc.id if parent_doc else "",
        status="todo", model=args.model, created=today(), updated=today(),
    )
    if touches:
        meta["touches"] = touches
    t = Doc(repo.tickets_dir / f"{tid}-{slugify(args.title)}.md", meta, ITEM_BODY, ITEM_FIELDS, repo.root)
    t.log(args.by, "Created.")
    t.save()
    ids = repo.read_order()
    repo.write_order([tid] + ids if args.top else ids + [tid])
    print(t.path.relative_to(repo.root))
    return 0


def cmd_feature(args) -> int:
    repo = resolve_repo(args.repo, args.workspace)
    repo.config()
    slug = args.slug or slugify(args.title, 40)
    path = repo.features_dir / f"{slug}.md"
    if path.exists():
        sys.exit(f"{path.relative_to(repo.root)} already exists")
    repo.features_dir.mkdir(parents=True, exist_ok=True)
    meta = {k: blank(k) for k in FEATURE_FIELDS}
    meta.update(id=slug, title=args.title, status="active", created=today(), updated=today())
    Doc(path, meta, FEATURE_BODY, FEATURE_FIELDS, repo.root).save()
    print(path.relative_to(repo.root))
    return 0


def cmd_move(args) -> int:
    repo = resolve_repo(args.repo, args.workspace)
    t = repo.find(args.id)
    if t.get("status") not in OPEN:
        sys.exit(f"{t.id} is {t.get('status')}; only open items are in the queue")
    ids = [i for i in (q.id for q in repo.queue()) if i != t.id]
    pos = max(1, min(args.position, len(ids) + 1))
    ids.insert(pos - 1, t.id)
    repo.write_order(ids)
    print(f"{t.id} is now #{pos} in {repo.slug}")
    return 0


def cmd_top(args) -> int:
    args.position = 1
    return cmd_move(args)


def cmd_claim(args) -> int:
    repo = resolve_repo(args.repo, args.workspace)
    t = repo.find(args.id)
    branch = repo.current_branch()
    if not branch.startswith(f"ticket/{t.id}"):
        print(f"warning: branch {branch!r} does not start with ticket/{t.id}", file=sys.stderr)
    t.meta.update(status="in-progress", owner=args.by, branch=branch)
    t.log(args.by, f"Claimed on {branch}.")
    t.save()
    return 0


def cmd_done(args) -> int:
    repo = resolve_repo(args.repo, args.workspace)
    t = repo.find(args.id)
    t.meta.update(status="done", owner=args.by)
    if args.pr:
        t.meta["pr"] = args.pr
    t.log(args.by, args.note or "Done.")
    t.save()
    return 0


def cmd_prune(args) -> int:
    repo = resolve_repo(args.repo, args.workspace)
    open_ids = {t.id for t in repo.items() if t.get("status") in OPEN}
    ids = repo.read_order()
    keep = [i for i in ids if i in open_ids]
    repo.write_order(keep)
    print(f"{repo.slug}: removed {len(ids) - len(keep)} closed or unknown ids from order.txt")
    return 0


def cmd_set(args) -> int:
    repo = resolve_repo(args.repo, args.workspace)
    t = repo.find(args.id)
    for pair in args.pairs:
        key, _, value = pair.partition("=")
        if key not in ITEM_FIELDS or key in ("id", "created", "updated"):
            sys.exit(f"cannot set {key}")
        if key == "model" and value not in MODELS:
            sys.exit(f"model must be one of: {', '.join(MODELS)}")
        t.meta[key] = load(key, f"[{value}]") if key in LISTS else value
    t.save()
    ids = repo.read_order()
    if t.get("status") in OPEN and t.id not in ids:
        repo.write_order(ids + [t.id])
    return 0


def cmd_log(args) -> int:
    repo = resolve_repo(args.repo, args.workspace)
    t = repo.find(args.id)
    t.log(args.by, " ".join(args.message))
    t.save()
    return 0


def lint_repo(repo: Repo) -> int:
    errs, warns = [], []
    try:
        cfg = repo.config()
        ts, fs = repo.items(), repo.features()
    except (ValueError, SystemExit) as e:
        print(f"{repo.slug}: {e}")
        return 1
    prefix = cfg["prefix"]
    feats = {}
    for f in fs:
        n = f"{repo.slug}/tickets/features/{f.path.name}"
        if f.id != f.path.stem:
            errs.append(f"{n}: id must match the file name ({f.path.stem})")
        if f.id in feats:
            errs.append(f"{n}: feature id {f.id} is used twice")
        feats[f.id] = f
        if not f.get("title"):
            errs.append(f"{n}: missing title")
        if f.get("status") not in FEATURE_STATUSES:
            errs.append(f"{n}: status must be one of {', '.join(FEATURE_STATUSES)}")
        if not f.section("Goal"):
            errs.append(f"{n}: needs a Goal")
    seen = {}
    for t in ts:
        n = f"{repo.slug}/tickets/{t.path.name}"
        for k in ("id", "type", "title", "status", "created", "updated"):
            if not t.get(k):
                errs.append(f"{n}: missing {k}")
        if t.id and not t.path.name.startswith(t.id + "-"):
            errs.append(f"{n}: file name must start with {t.id}-")
        if t.id in seen:
            errs.append(f"{n}: id {t.id} is also used by {seen[t.id]}")
        seen[t.id] = n
        if not t.id.startswith(prefix + "-"):
            errs.append(f"{n}: ids for {repo.slug} must start with {prefix}-")
        if t.get("type") not in TYPES:
            errs.append(f"{n}: type must be task or bug")
        if t.get("status") not in STATUSES:
            errs.append(f"{n}: status must be one of {', '.join(STATUSES)}")
        if t.get("type") == "task" and t.get("feature") not in feats:
            errs.append(f"{n}: task needs a feature that exists in tickets/features/")
        if t.get("type") == "bug" and t.get("feature"):
            errs.append(f"{n}: bugs don't belong to a feature")
        if t.get("parent"):
            if t.get("parent") == t.id:
                errs.append(f"{n}: ticket cannot be its own parent")
            elif t.get("parent") not in {x.id for x in ts}:
                errs.append(f"{n}: parent {t.get('parent')} does not exist in {repo.slug}")
        status = t.get("status")
        if status in OPEN and t.get("model") not in MODELS:
            errs.append(f"{n}: model must be one of {', '.join(MODELS)}")
        if status == "todo":
            if not t.section("Why"):
                errs.append(f"{n}: needs a Why")
            if not re.search(r"^- \[[ x]\] \S", t.section("Acceptance criteria"), re.M):
                errs.append(f"{n}: needs acceptance criteria")
            if not t.get("touches"):
                errs.append(f"{n}: needs touches (`next` can't check overlap without them)")
        if status == "in-progress" and not t.get("owner"):
            errs.append(f"{n}: in-progress needs an owner")
        if status == "blocked" and not t.get("blocked_on"):
            errs.append(f"{n}: blocked needs blocked_on")
    order = repo.read_order()
    if len(order) != len(set(order)):
        errs.append(f"{repo.slug}/tickets/order.txt: an id is listed twice")
    by_id = {t.id: t for t in ts}
    for i in order:
        if i not in by_id:
            errs.append(f"{repo.slug}/tickets/order.txt: {i} doesn't exist")
        elif by_id[i].get("status") not in OPEN:
            warns.append(f"warning: {repo.slug}/tickets/order.txt: {i} is {by_id[i].get('status')}; `wait-tickets prune` removes it")
    for t in ts:
        if t.get("status") in OPEN and t.id not in order:
            errs.append(f"{repo.slug}/tickets/order.txt: open item {t.id} is missing")
    for e in warns + errs:
        print(e)
    if errs:
        return 1
    print(f"{repo.slug}: {len(fs)} features, {len(ts)} tasks and bugs OK")
    return 0


def cmd_lint(args) -> int:
    if args.all:
        rc = 0
        for repo in discover_repos(args.workspace):
            rc |= lint_repo(repo)
        return rc
    return lint_repo(resolve_repo(args.repo, args.workspace))


# ---------------------------------------------------------------- board

def first_para(text: str, limit: int = 220) -> str:
    para = re.split(r"\n\s*\n", text.strip())[0] if text.strip() else ""
    para = re.sub(r"\s+", " ", re.sub(r"`|\*\*", "", para))
    return para if len(para) <= limit else para[: limit - 1].rsplit(" ", 1)[0] + "…"


def md_inline(text: str) -> str:
    out, pos = [], 0
    for m in re.finditer(r"`([^`]+)`", text):
        out.append(md_span(text[pos:m.start()]))
        out.append(f"<code>{html.escape(m.group(1))}</code>")
        pos = m.end()
    out.append(md_span(text[pos:]))
    return "".join(out)


def md_span(text: str) -> str:
    t = html.escape(text, quote=False)
    t = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", lambda m: f'<a href="{html.escape(m.group(2))}">{m.group(1)}</a>', t)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    return re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", t)


def md_cells(row: str) -> list[str]:
    return [c.strip() for c in row.strip().strip("|").split("|")]


def md_list(lines: list[str]) -> str:
    out, stack = [], []
    for line in lines:
        m = re.match(r"(\s*)([-*]|\d+\.)\s+(.*)", line)
        if not m:
            if out:
                out[-1] = out[-1][:-5] + " " + md_inline(line.strip()) + "</li>"
            continue
        indent, tag = len(m.group(1)), "ol" if m.group(2)[0].isdigit() else "ul"
        while stack and indent < stack[-1][0]:
            out.append(f"</{stack.pop()[1]}></li>")
            if out[-2].endswith("</li>"):
                out[-2] = out[-2][:-5]
        if not stack or indent > stack[-1][0]:
            if stack and out and out[-1].endswith("</li>"):
                out[-1] = out[-1][:-5]
            stack.append((indent, tag))
            out.append(f"<{tag}>")
        body = m.group(3)
        box = re.match(r"\[([ xX])\]\s*(.*)", body)
        if box:
            done = box.group(1) != " "
            out.append(f'<li class="check{" ok" if done else ""}"><span class="box">{"✓" if done else ""}</span>{md_inline(box.group(2))}</li>')
        else:
            out.append(f"<li>{md_inline(body)}</li>")
    while stack:
        out.append(f"</{stack.pop()[1]}>" + ("</li>" if stack else ""))
    return "".join(out)


def md_html(text: str) -> str:
    blocks, lines, i = [], text.strip("\n").splitlines(), 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
        elif line.startswith("```"):
            j = i + 1
            while j < len(lines) and not lines[j].startswith("```"):
                j += 1
            blocks.append(f"<pre><code>{html.escape(chr(10).join(lines[i + 1:j]))}</code></pre>")
            i = j + 1
        elif m := re.match(r"(#{1,6})\s+(.*)", line):
            level = min(len(m.group(1)) + 1, 6)
            blocks.append(f"<h{level}>{md_inline(m.group(2))}</h{level}>")
            i += 1
        elif line.lstrip().startswith("|") and i + 1 < len(lines) and re.match(r"\s*\|[\s:|-]+\|\s*$", lines[i + 1]):
            head, j, rows = md_cells(line), i + 2, []
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                rows.append(md_cells(lines[j]))
                j += 1
            th = "".join(f"<th>{md_inline(c)}</th>" for c in head)
            tb = "".join("<tr>" + "".join(f"<td>{md_inline(c)}</td>" for c in r) + "</tr>" for r in rows)
            blocks.append(f'<div class="tbl"><table><thead><tr>{th}</tr></thead><tbody>{tb}</tbody></table></div>')
            i = j
        elif re.match(r"\s*([-*]|\d+\.)\s+", line):
            j = i
            while j < len(lines) and lines[j].strip() and (re.match(r"\s*([-*]|\d+\.)\s+", lines[j]) or lines[j].startswith(" ")):
                j += 1
            blocks.append(md_list(lines[i:j]))
            i = j
        else:
            j = i
            while j < len(lines) and lines[j].strip() and not re.match(r"(#{1,6}\s|```|\s*([-*]|\d+\.)\s|\s*\|)", lines[j]):
                j += 1
            j = max(j, i + 1)
            blocks.append(f"<p>{md_inline(' '.join(l.strip() for l in lines[i:j]))}</p>")
            i = j
    return "".join(blocks)


def ticket_view(repo: Repo, d: Doc, kind: str, children: list[Doc] | None = None) -> str:
    e = html.escape
    keys = ["type", "status", "model", "feature", "parent", "owner", "branch", "pr", "blocked_on", "created", "updated"] if kind == "item" else ["status", "created", "updated"]
    meta = f"<dt>project</dt><dd>{e(repo.config()['name'])} (<code>{e(repo.slug)}</code>)</dd>"
    for k in keys:
        v = d.get(k)
        if not v:
            continue
        if k == "parent":
            meta += f'<dt>parent</dt><dd><a href="#{e(repo.slug)}-{e(v)}">{e(v)}</a></dd>'
        else:
            meta += f"<dt>{e(k.replace('_', ' '))}</dt><dd>{e(', '.join(v) if isinstance(v, list) else str(v))}</dd>"
    if children:
        links = ", ".join(f'<a href="#{e(repo.slug)}-{e(c.id)}">{e(c.id)}</a> ({e(c.get("status"))})' for c in children)
        meta += f"<dt>sub-tickets</dt><dd>{links}</dd>"
    touches = d.get("touches") if kind == "item" else []
    if touches:
        meta += "<dt>touches</dt><dd>" + "".join(f"<code>{e(t)}</code> " for t in touches) + "</dd>"
    folder = "tickets/features" if kind == "feature" else "tickets"
    vid = f"{repo.slug}-f-{d.id}" if kind == "feature" else f"{repo.slug}-{d.id}"
    return (
        f'<template id="view-{e(vid)}"><div class="kind">{e(repo.slug)} · {e(d.id)}</div>'
        f'<h2>{e(d.get("title"))}</h2><dl class="meta">{meta}</dl>'
        f'<div class="md">{md_html(d.body)}</div>'
        f'<p class="src"><a href="{e(repo.blob(f"{folder}/{d.path.name}"))}">Source</a></p></template>'
    )


def card(repo: Repo, t: Doc, pos: int | None, prs: dict, is_next: bool, show_project: bool = False, children: list[Doc] | None = None) -> str:
    e = html.escape
    src = f"#{repo.slug}-{t.id}"
    status = t.get("status")
    chip = ""
    if "url" in prs.get(t.id, {}):
        chip = f'<a class="chip review" href="{e(prs[t.id]["url"])}">In review · PR #{prs[t.id]["number"]}</a>'
    elif t.id in prs:
        chip = f'<span class="chip work" title="{e(prs[t.id].get("branch", ""))}">In progress</span>'
    elif status == "in-progress":
        chip = f'<span class="chip work">In progress{" · " + e(t.get("owner")) if t.get("owner") else ""}</span>'
    elif status == "blocked":
        chip = '<span class="chip blocked">Blocked</span>'
    elif is_next:
        chip = '<span class="chip next">Up next</span>'
    why = first_para(t.section("Why"))
    ask = f'<p class="ask">{e(t.get("blocked_on"))}</p>' if t.get("blocked_on") else ""
    num = f'<span class="pos">#{pos}</span>' if pos else ""
    model = f'<span class="model">{e(t.get("model"))}</span>' if t.get("model") else ""
    proj = f'<span class="proj" style="--accent:{e(repo.config().get("accent", "#8fd16a"))}">{e(repo.config()["name"])}</span>' if show_project else ""
    par = f'<a class="sub" href="#{e(repo.slug)}-{e(t.get("parent"))}">↳ {e(t.get("parent"))}</a>' if t.get("parent") else ""
    sub_badge = ""
    if children:
        done_c = sum(1 for c in children if c.get("status") == "done")
        sub_badge = f'<span class="sub">{done_c}/{len(children)} sub-tickets</span>'
    cls = "tk next" if is_next else "tk"
    return (
        f'<article class="{cls}" data-repo="{e(repo.slug)}" data-status="{e(status)}" data-model="{e(t.get("model"))}">'
        f'<div class="top">{num}{proj}<a class="id" href="{src}">{e(t.id)}</a>{par}{sub_badge}{chip}</div>'
        f'<h4>{e(t.get("title"))}</h4>{f"<p class=why>{e(why)}</p>" if why else ""}{ask}{model}</article>'
    )


def done_list(repo: Repo, done: list[Doc]) -> str:
    if not done:
        return ""
    e = html.escape
    lis = "".join(f'<li><a href="#{e(repo.slug)}-{e(t.id)}">{e(t.id)}</a> {e(t.get("title"))}</li>' for t in done)
    return f'<details class="done"><summary>Done ({len(done)})</summary><ul>{lis}</ul></details>'


BOARD_CSS = """
:root{--bg:#f6f3ee;--paper:#fffdfa;--ink:#1d1a16;--muted:#6f675c;--rule:#d9d1c4;--soft:#ece6dc;--ask:#b87300;--bug:#c0392b;--ok:#2e7d32;
--serif:"Fraunces",Georgia,serif;--sans:"Inter",system-ui,sans-serif;--mono:"JetBrains Mono",ui-monospace,Menlo,monospace}
@media (prefers-color-scheme:dark){:root{--bg:#16140f;--paper:#1e1b16;--ink:#f1ece3;--muted:#a69d8f;--rule:#3a352d;--soft:#2a261f;--ask:#f0c060;--bug:#ff8a7a;--ok:#8fd16a}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 var(--sans)}
a{color:inherit}
.wrap{max-width:1080px;margin:0 auto;padding:24px 20px 64px}
.mast{text-align:center;border-bottom:3px double var(--ink);padding-bottom:12px}
.kick{font:600 12px/1 var(--sans);letter-spacing:.14em;text-transform:uppercase;color:var(--muted)}
h1{margin:6px 0 4px;font:800 clamp(38px,8vw,72px)/.95 var(--serif);letter-spacing:-1.2px}
.dateline{display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:var(--muted);border-top:1px solid var(--ink);padding-top:8px;margin-top:8px}
.dateline code{font:500 12px var(--mono);text-transform:none;letter-spacing:0;color:var(--ink);background:var(--soft);padding:1px 6px;border-radius:3px}
.bar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:center;padding:12px 0;border-bottom:1px solid var(--rule)}
.tabs{display:inline-flex;gap:6px}
.tabs button{border:0;background:transparent;color:var(--muted);font:600 12.5px/1 var(--sans);text-transform:uppercase;letter-spacing:.12em;padding:6px 14px;border-radius:999px;cursor:pointer}
.tabs button.on{background:var(--ink);color:var(--bg)}
.filters{display:flex;flex-wrap:wrap;gap:8px}
.filters select{background:var(--paper);color:var(--ink);border:1px solid var(--rule);border-radius:4px;padding:6px 10px;font:500 13px/1 var(--sans)}
.active-band{margin-top:22px;background:var(--paper);border:1px solid var(--rule);border-left:4px solid var(--ink);border-radius:4px;padding:14px 16px}
.active-band h2{margin:0 0 10px;font:600 12px/1 var(--sans);text-transform:uppercase;letter-spacing:.14em;color:var(--muted)}
.active-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:10px}
.game{margin-top:32px;border-top:3px solid var(--accent,var(--ink));padding-top:14px}
.gh{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px 16px}
.gh h2{margin:0;font:700 28px/1.05 var(--serif);letter-spacing:-.4px}
.gh .counts,.gh .docs{font:500 13px/1.4 var(--sans);color:var(--muted)}
.nextup{margin:8px 0 0;font:500 14px/1.4 var(--sans);color:var(--muted)}
.nextup b{color:var(--ink)}
.panels{margin-top:14px;display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;align-items:start}
.panel{min-width:0;background:var(--paper);border:1px solid var(--rule);border-radius:4px;padding:14px;display:grid;gap:10px}
.panel h3{margin:0;font:700 20px/1.15 var(--serif);display:flex;justify-content:space-between;align-items:baseline;gap:10px}
.panel h3 small{font:600 11px/1 var(--sans);letter-spacing:.12em;text-transform:uppercase;color:var(--muted)}
.panel .kind{font:600 11px/1 var(--sans);letter-spacing:.14em;text-transform:uppercase;color:var(--muted)}
.panel.bugs .kind{color:var(--bug)}
.panel .goal,.empty{margin:0;color:var(--muted);font-size:14px}
.global-list{margin-top:20px;display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:14px}
.tk{background:var(--bg);border:1px solid var(--rule);border-radius:4px;padding:11px 12px;display:grid;gap:6px;min-width:0}
.tk.next{border-color:var(--accent,var(--ink));box-shadow:inset 3px 0 0 var(--accent,var(--ink))}
.tk .top{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.tk .pos{font:700 11px/1 var(--mono);color:var(--bg);background:var(--ink);padding:3px 6px;border-radius:3px}
.tk .proj{font:600 11px/1 var(--sans);color:#fff;background:var(--accent,var(--ink));padding:3px 7px;border-radius:3px}
.tk .id{font:700 12px/1 var(--mono);text-decoration:none;border-bottom:1px solid var(--rule)}
.tk .sub{font:500 11px/1 var(--mono);color:var(--muted);background:var(--soft);border:1px solid var(--rule);padding:2px 6px;border-radius:3px;text-decoration:none}
.chip{font:600 11px/1 var(--sans);padding:3px 7px;border-radius:3px;text-decoration:none;margin-left:auto}
.chip.next{background:#f3c14b;color:#3a2a00}
.chip.work{background:var(--ok);color:#fff}
.chip.review{background:var(--ink);color:var(--bg)}
.chip.blocked{background:var(--ask);color:#fff}
.tk h4{margin:0;font:700 16px/1.25 var(--serif)}
.tk p{margin:0;font-size:14px;line-height:1.45}
.tk .why{color:var(--muted)}
.tk .model{justify-self:start;font:500 11px/1 var(--mono);color:var(--muted);border:1px solid var(--rule);background:var(--paper);padding:3px 6px;border-radius:3px}
.tk .model::before{content:"Model: "}
.tk .ask{color:var(--ask);font-weight:500}
details.done{border-top:1px solid var(--soft);padding-top:8px}
details.done summary{cursor:pointer;font:600 11px/1.4 var(--sans);letter-spacing:.12em;text-transform:uppercase;color:var(--muted)}
details.done ul{margin:8px 0 2px;padding-left:18px;display:grid;gap:4px;font-size:14px}
dialog.reader{width:min(760px,calc(100vw - 32px));max-height:calc(100dvh - 48px);padding:0;border:1px solid var(--rule);border-radius:6px;background:var(--paper);color:var(--ink)}
dialog.reader::backdrop{background:rgba(22,20,15,.65)}
dialog.reader .in{padding:24px 26px 28px;overflow:auto}
dialog.reader .x{position:sticky;top:0;float:right;font:600 12px/1 var(--sans);background:var(--soft);color:var(--ink);border:1px solid var(--rule);border-radius:999px;padding:7px 12px;cursor:pointer}
dialog.reader h2{margin:4px 0 12px;font:700 26px/1.15 var(--serif)}
dialog.reader .meta{display:grid;grid-template-columns:auto 1fr;gap:4px 14px;margin:0 0 18px;font:500 13px/1.4 var(--mono);color:var(--muted)}
dialog.reader .meta dt{text-transform:uppercase;letter-spacing:.08em}
dialog.reader .meta dd{margin:0;color:var(--ink);overflow-wrap:anywhere}
.md h3{margin:20px 0 8px;font:600 12px/1.3 var(--sans);letter-spacing:.14em;text-transform:uppercase;color:var(--muted);border-bottom:1px solid var(--soft);padding-bottom:4px}
.md p{margin:0 0 10px;line-height:1.55}
.md ul,.md ol{margin:0 0 10px;padding-left:22px}
.md li.check{list-style:none;margin-left:-22px;display:flex;gap:8px}
.md .box{flex:none;width:16px;height:16px;margin-top:4px;border:1.5px solid var(--muted);border-radius:3px;font:700 11px/13px var(--mono);text-align:center;color:var(--bg)}
.md li.check.ok .box{background:var(--ok);border-color:var(--ok)}
.md code,dialog.reader code{font:500 .86em var(--mono);background:var(--soft);padding:1px 5px;border-radius:3px}
.md pre{background:var(--soft);padding:10px 12px;border-radius:4px;overflow:auto}
.hidden{display:none!important}
footer{text-align:center;margin-top:48px;padding-top:16px;border-top:1px solid var(--rule);color:var(--muted);font-size:13px}
"""


def cmd_board(args) -> int:
    e = html.escape
    repos = [resolve_repo(args.repo, args.workspace)] if args.repo else discover_repos(args.workspace)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    sections, views, active_cards, global_items = [], [], [], []
    repo_opts = []

    for repo in repos:
        cfg = repo.config()
        ts, fs = repo.items(), repo.features()
        prs = repo.in_flight(remote=args.prs) or {}
        q = repo.queue()
        pos = {t.id: n for n, t in enumerate(q, 1)}
        ready = startable(q, prs)
        first = ready[0] if ready else None

        kids: dict[str, list[Doc]] = {}
        for t in ts:
            if t.get("parent"):
                kids.setdefault(t.get("parent"), []).append(t)

        views.extend(ticket_view(repo, t, "item", kids.get(t.id)) for t in ts)
        views.extend(ticket_view(repo, f, "feature") for f in fs)
        repo_opts.append(f'<option value="{e(repo.slug)}">{e(cfg["name"])}</option>')

        for t in q:
            is_next = first is not None and t.id == first.id
            if t.get("status") in ("in-progress", "blocked") or t.id in prs:
                active_cards.append(card(repo, t, pos.get(t.id), prs, False, show_project=True, children=kids.get(t.id)))
            rank = (0 if (t.get("status") == "in-progress" or t.id in prs) else 1 if t.get("status") == "blocked" else 2, pos[t.id], repo.slug)
            global_items.append((rank, card(repo, t, pos.get(t.id), prs, is_next, show_project=True, children=kids.get(t.id))))

        by_queue = lambda t: pos.get(t.id, 10**6)
        panels = []
        def feature_rank(f):
            tops = [pos[t.id] for t in ts if t.get("feature") == f.id and t.id in pos]
            return (f.get("status") != "active", min(tops) if tops else 10**6, f.id)

        for f in sorted(fs, key=feature_rank):
            mine = [t for t in ts if t.get("type") == "task" and t.get("feature") == f.id]
            open_ = sorted((t for t in mine if t.get("status") in OPEN), key=by_queue)
            done = [t for t in mine if t.get("status") == "done"]
            cards = "".join(card(repo, t, pos.get(t.id), prs, first is not None and t.id == first.id, children=kids.get(t.id)) for t in open_) or '<p class="empty">No open tasks.</p>'
            parked = " <small>parked</small>" if f.get("status") == "parked" else ""
            goal = first_para(f.section("Goal"), 260)
            panels.append(
                f'<section class="panel feature"><div class="kind">Feature</div>'
                f'<h3><a href="#{e(repo.slug)}-f-{e(f.id)}" style="color:inherit;text-decoration:none">{e(f.get("title"))}</a>{parked}<small>{len(open_)} open</small></h3>'
                f'{f"<p class=goal>{e(goal)}</p>" if goal else ""}{cards}{done_list(repo, done)}</section>'
            )

        bugs = [t for t in ts if t.get("type") == "bug"]
        open_bugs = sorted((t for t in bugs if t.get("status") in OPEN), key=by_queue)
        bug_cards = "".join(card(repo, t, pos.get(t.id), prs, first is not None and t.id == first.id, children=kids.get(t.id)) for t in open_bugs) or '<p class="empty">No open bugs.</p>'
        panels.append(
            f'<section class="panel bugs"><div class="kind">Bugs</div><h3>Bug list<small>{len(open_bugs)} open</small></h3>'
            f'{bug_cards}{done_list(repo, [t for t in bugs if t.get("status") == "done"])}</section>'
        )

        nextup = (
            f'<p class="nextup">Up next: <b>#{pos[first.id]} {e(first.id)}</b> {e(first.get("title"))}</p>'
            if first else '<p class="nextup">Nothing can start until work in flight lands.</p>' if q
            else '<p class="nextup">Nothing queued.</p>'
        )
        counts = f"{len(fs)} features · {sum(1 for t in q if t.get('type') == 'task')} open tasks · {len(open_bugs)} open bugs"
        docs = " ".join(f'<a href="{e(repo.blob(d))}">{e(Path(d).name)}</a>' for d in cfg.get("docs", []))
        sections.append(
            f'<section class="game" id="{e(repo.slug)}" style="--accent:{e(cfg.get("accent", "#8fd16a"))}">'
            f'<div class="gh"><h2>{e(cfg["name"])}</h2><span class="counts">{e(counts)}</span><span class="docs">{docs}</span></div>'
            f'{nextup}<div class="panels">{"".join(panels)}</div></section>'
        )

    global_items.sort(key=lambda x: x[0])
    global_html = "".join(c for _, c in global_items) or '<p class="empty">No open tickets across wait-projects.</p>'
    active_html = (
        f'<section class="active-band"><h2>In flight right now ({len(active_cards)})</h2>'
        f'<div class="active-grid">{"".join(active_cards)}</div></section>'
        if active_cards else
        '<section class="active-band"><h2>In flight right now (0)</h2><p class="empty">No tickets are currently in-progress or blocked.</p></section>'
    )
    model_opts = "".join(f'<option value="{e(m)}">{e(m)}</option>' for m in MODELS)

    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>The Wait Weekly · Task Board</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,500;9..144,700;9..144,800&family=Inter:wght@400;500;600&family=JetBrains+Mono:wght@500;700&display=swap">
<style>{BOARD_CSS}</style>
</head>
<body>
<div class="wrap">
<header class="mast">
  <div class="kick">The Wait Weekly · Workshop Queue</div>
  <h1>Task Board</h1>
  <div class="dateline">
    <span>Next: <code>wait-tickets next</code></span>
    <span>Active: <code>wait-tickets active</code></span>
    <span>Rebuilt {e(stamp)}</span>
  </div>
</header>
<div class="bar">
  <div class="tabs">
    <button id="tab-proj" class="on" type="button">By Project ({len(repos)})</button>
    <button id="tab-glob" type="button">Global Queue ({len(global_items)})</button>
  </div>
  <div class="filters hidden" id="glob-filters">
    <select id="f-repo"><option value="">All projects</option>{"".join(repo_opts)}</select>
    <select id="f-status"><option value="">All statuses</option><option value="in-progress">In progress</option><option value="blocked">Blocked</option><option value="todo">Todo</option></select>
    <select id="f-model"><option value="">All models</option>{model_opts}</select>
  </div>
</div>
{active_html}
<div id="view-projects">{"".join(sections)}</div>
<div id="view-global" class="global-list hidden">{global_html}</div>
<footer>Generated by <code>wait-tickets board</code> from <code>{e(str(args.workspace))}</code>.</footer>
<dialog class="reader" id="reader"><div class="in"><button class="x" type="button">Close</button><div id="reader-body"></div></div></dialog>
{"".join(views)}
<script>
(()=>{{
  const d=document.getElementById("reader"),b=document.getElementById("reader-body");
  const show=()=>{{const id=decodeURIComponent(location.hash.slice(1)),t=id&&document.getElementById("view-"+id);
    if(!t){{if(d.open)d.close();return}}b.replaceChildren(t.content.cloneNode(true));if(!d.open)d.showModal();d.querySelector(".in").scrollTop=0}};
  const clear=()=>{{if(location.hash)history.pushState("",document.title,location.pathname+location.search)}};
  d.querySelector(".x").onclick=()=>d.close();d.addEventListener("close",clear);
  d.addEventListener("click",ev=>{{if(ev.target===d)d.close()}});addEventListener("hashchange",show);show();

  const tp=document.getElementById("tab-proj"),tg=document.getElementById("tab-glob");
  const vp=document.getElementById("view-projects"),vg=document.getElementById("view-global"),gf=document.getElementById("glob-filters");
  tp.onclick=()=>{{tp.classList.add("on");tg.classList.remove("on");vp.classList.remove("hidden");vg.classList.add("hidden");gf.classList.add("hidden")}};
  tg.onclick=()=>{{tg.classList.add("on");tp.classList.remove("on");vg.classList.remove("hidden");vp.classList.add("hidden");gf.classList.remove("hidden")}};
  const fr=document.getElementById("f-repo"),fs=document.getElementById("f-status"),fm=document.getElementById("f-model");
  const filt=()=>{{for(const c of vg.querySelectorAll(".tk")){{
    const ok=(!fr.value||c.dataset.repo===fr.value)&&(!fs.value||c.dataset.status===fs.value)&&(!fm.value||c.dataset.model===fm.value);
    c.classList.toggle("hidden",!ok)}}}};
  fr.onchange=fs.onchange=fm.onchange=filt;
}})();
</script>
</div>
</body>
</html>
"""
    out = Path(args.out) if args.out else (args.workspace / "board.html")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page)
    print(f"wrote {out}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE, help="Root folder containing wait-projects repos")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init"); p.add_argument("--repo"); p.add_argument("--prefix", required=True)
    p.add_argument("--name", required=True); p.add_argument("--accent", default="#8fd16a")
    p.add_argument("--repo-url"); p.add_argument("--docs", nargs="*", default=[])

    p = sub.add_parser("list"); p.add_argument("--all", action="store_true"); p.add_argument("--repo")
    p.add_argument("--feature"); p.add_argument("--type", choices=TYPES)

    p = sub.add_parser("active"); p.add_argument("--prs", action="store_true")

    p = sub.add_parser("next"); p.add_argument("--repo"); p.add_argument("--type", choices=TYPES)
    p.add_argument("--json", action="store_true"); p.add_argument("--offline", action="store_true")

    p = sub.add_parser("new"); p.add_argument("kind", choices=TYPES); p.add_argument("--repo")
    p.add_argument("--title", required=True); p.add_argument("--feature"); p.add_argument("--parent")
    p.add_argument("--top", action="store_true"); p.add_argument("--by", default="unknown")
    p.add_argument("--model", required=True, choices=MODELS)
    p.add_argument("--touches", help="comma-separated paths the work will change")

    p = sub.add_parser("feature"); p.add_argument("--repo"); p.add_argument("--title", required=True)
    p.add_argument("--slug"); p.add_argument("--by", default="unknown")

    p = sub.add_parser("top"); p.add_argument("id"); p.add_argument("--repo")
    p = sub.add_parser("move"); p.add_argument("id"); p.add_argument("position", type=int); p.add_argument("--repo")
    p = sub.add_parser("claim"); p.add_argument("id"); p.add_argument("--by", required=True); p.add_argument("--repo")
    p = sub.add_parser("done"); p.add_argument("id"); p.add_argument("--by", required=True)
    p.add_argument("--pr"); p.add_argument("--note"); p.add_argument("--repo")
    p = sub.add_parser("set"); p.add_argument("id"); p.add_argument("pairs", nargs="+"); p.add_argument("--repo")
    p = sub.add_parser("log"); p.add_argument("id"); p.add_argument("--by", required=True)
    p.add_argument("message", nargs="+"); p.add_argument("--repo")
    p = sub.add_parser("prune"); p.add_argument("--repo")
    p = sub.add_parser("lint"); p.add_argument("--all", action="store_true"); p.add_argument("--repo")
    p = sub.add_parser("board"); p.add_argument("--out"); p.add_argument("--prs", action="store_true"); p.add_argument("--repo")

    args = ap.parse_args()
    return globals()[f"cmd_{args.cmd}"](args)


if __name__ == "__main__":
    sys.exit(main())
