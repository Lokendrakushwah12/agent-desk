#!/usr/bin/env python3
"""Agent Desk: a local, read-only dashboard of what your coding agents load and what fills your disk.

    python3 dashboard.py          -> http://127.0.0.1:4322
    python3 dashboard.py --check  -> run the self-check and exit

Binds to 127.0.0.1 only. Never writes, deletes or moves anything. Secret values are masked before they
leave this process. Standard library only (Python 3.11+, macOS or Linux).
"""
import difflib, json, os, re, shutil, subprocess, sys, threading, time, tomllib
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home()
HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", "4322"))
STORAGE_TTL = 30 * 60  # storage scans are slow; reuse one for half an hour unless asked to rescan


# ---------- helpers ----------
def tilde(p):
    s = str(p)
    return "~" + s[len(str(HOME)):] if s.startswith(str(HOME)) else s


def read(p, limit=2_000_000):
    try:
        with open(p, "r", errors="ignore") as f:
            return f.read(limit)
    except OSError:
        return ""


def load_json(p):
    try:
        return json.loads(read(p) or "{}")
    except ValueError:
        return {}


def tokens(text):
    return len(text) // 4  # ponytail: ~4 chars per token; plug in a real tokenizer if exact counts matter


def mtime(p):
    try:
        return int(Path(p).stat().st_mtime)
    except OSError:
        return None


SECRET_ARG = re.compile(r"^(sk-|ghp_|gho_|xox[abp]-|AKIA|AIza|eyJ)|^[A-Za-z0-9_\-]{32,}$")


def mask(v):
    v = str(v)
    return v[:4] + "…" + f"({len(v)} chars)" if len(v) > 4 else "••••"


def clean_args(args):
    """Command-line args with anything that looks like a credential masked."""
    out, hide_next = [], False
    for a in map(str, args or []):
        if hide_next or SECRET_ARG.search(a):
            out.append(mask(a)); hide_next = False; continue
        if "=" in a and re.search(r"(key|token|secret|password)", a.split("=")[0], re.I):
            k, v = a.split("=", 1); out.append(f"{k}={mask(v)}"); continue
        hide_next = bool(re.match(r"--?[\w-]*(key|token|secret|password)$", a, re.I))
        out.append(a)
    return out


# ---------- projects the agents know about ----------
def projects():
    seen = set(load_json(HOME / ".claude.json").get("projects", {}))
    codex = read(HOME / ".codex/config.toml")
    try:
        seen |= set(tomllib.loads(codex).get("projects", {}))
    except tomllib.TOMLDecodeError:
        pass
    return sorted(p for p in seen if Path(p).is_dir() and Path(p) != HOME and "/worktrees/" not in p)


# ---------- skills ----------
def frontmatter(text):
    m = re.match(r"^---\s*\n(.*?)\n---", text, re.S)
    if not m:
        return {}
    out, key = {}, None
    for line in m.group(1).splitlines():
        km = re.match(r"^([A-Za-z_-]+):\s*(.*)$", line)
        if km:
            key, val = km.group(1).lower(), km.group(2).strip()
            out[key] = "" if val in (">", "|", ">-", "|-") else val.strip("\"'")
        elif key and line.startswith((" ", "\t")):
            out[key] = (out[key] + " " + line.strip()).strip()
    return out


def skill_roots(projs):
    roots = [
        (HOME / ".agents/skills", "Shared", "~/.agents/skills"),
        (HOME / ".claude/skills", "Claude Code", "~/.claude/skills"),
        (HOME / ".cursor/skills", "Cursor", "~/.cursor/skills"),
        (HOME / ".cursor/skills-cursor", "Cursor", "Cursor built-in"),
        (HOME / ".cursor/plugins/cache", "Cursor", "Cursor plugins"),
        (HOME / ".cursor/plugins/local", "Cursor", "Cursor plugins"),
        (HOME / ".codex/skills", "Codex", "~/.codex/skills"),
        (HOME / ".gemini/skills", "Gemini", "~/.gemini/skills"),
    ]
    # Claude plugins: only the versions actually installed, not every cached copy
    enabled = load_json(HOME / ".claude/settings.json").get("enabledPlugins", {})
    for pid, installs in load_json(HOME / ".claude/plugins/installed_plugins.json").get("plugins", {}).items():
        if enabled.get(pid) is False:
            continue
        for path in {i.get("installPath") for i in installs if i.get("installPath")}:
            roots.append((Path(path), "Claude Code", "plugin · " + pid.split("@")[0]))
    for p in projs:
        for sub, agent in ((".claude/skills", "Claude Code"), (".agents/skills", "Shared"),
                           (".cursor/skills", "Cursor"), (".codex/skills", "Codex")):
            roots.append((Path(p) / sub, agent, "project · " + Path(p).name))
    return roots


def find_skill_dirs(root, depth=6):
    if not root.is_dir():
        return
    base = len(root.parts)
    for d, dirs, files in os.walk(root, followlinks=True):
        if "SKILL.md" in files:
            yield Path(d)
            dirs[:] = []
            continue
        if len(Path(d).parts) - base >= depth:
            dirs[:] = []
        dirs[:] = [x for x in dirs if x not in ("node_modules", ".git")]


def scan_skills(projs, usage):
    by_real = {}
    for root, agent, source in skill_roots(projs):
        for d in find_skill_dirs(root):
            real = os.path.realpath(d)
            text = read(d / "SKILL.md", 200_000)
            fm = frontmatter(text)
            s = by_real.setdefault(real, {
                "name": fm.get("name") or d.name,
                "description": fm.get("description", ""),
                "agents": [], "sources": [], "paths": [],
                "linked": False,
                "session_tokens": tokens((fm.get("name") or d.name) + fm.get("description", "")),
                "body_tokens": tokens(text),
                "modified": mtime(d / "SKILL.md"),
            })
            if agent not in s["agents"]:
                s["agents"].append(agent)
            if source not in s["sources"]:
                s["sources"].append(source)
            s["paths"].append(tilde(d))
            s["linked"] = s["linked"] or os.path.realpath(d) != os.path.abspath(d)
    skills = list(by_real.values())
    for s in skills:
        s["uses_30d"] = usage.get(s["name"]) if usage is not None else None
    return sorted(skills, key=lambda s: s["name"].lower())


def claude_skill_usage(days=30):
    """How often Claude Code called each skill in the last N days, from its local transcripts."""
    root = HOME / ".claude/projects"
    if not root.is_dir():
        return {}
    cmd = (f"find {sh(root)} -name '*.jsonl' -mtime -{days} -print0 | xargs -0 grep -ohE "
           r"""'"name":"Skill","input":\{"skill":"[^"]+"' 2>/dev/null""")
    out = run(["nice", "-n", "10", "sh", "-c", cmd], timeout=300)
    counts = {}
    for m in re.finditer(r'"skill":"([^"]+)"', out):
        name = m.group(1).split(":")[-1]  # plugin skills are "plugin:skill"
        counts[name] = counts.get(name, 0) + 1
    return counts


# ---------- instruction files, MCP servers, other setup ----------
INSTRUCTION_FILES = [("CLAUDE.md", "Claude Code"), ("AGENTS.md", "Codex / shared"), ("GEMINI.md", "Gemini"),
                     (".cursorrules", "Cursor"), (".github/copilot-instructions.md", "Copilot")]


def instruction_file(path, agent, scope):
    text = read(path)
    imports = re.findall(r"^@(\S+)", text, re.M)
    extra = 0
    for imp in imports:  # CLAUDE.md "@file" imports load too
        extra += tokens(read((Path(path).parent / os.path.expanduser(imp))))
    return {"path": tilde(path), "agent": agent, "scope": scope, "tokens": tokens(text) + extra,
            "imports": imports, "modified": mtime(path), "_text": text}


def scan_setup(projs):
    files = []
    g = [(HOME / ".claude/CLAUDE.md", "Claude Code"), (HOME / ".codex/AGENTS.md", "Codex"),
         (HOME / ".gemini/GEMINI.md", "Gemini"), (HOME / ".copilot/copilot-instructions.md", "Copilot")]
    g += [(p, "Claude Code") for p in sorted((HOME / ".claude/rules").glob("**/*.md"))]
    files += [instruction_file(p, a, "global") for p, a in g if p.is_file()]
    for proj in projs:
        P = Path(proj)
        for rel, agent in INSTRUCTION_FILES:
            if (P / rel).is_file():
                files.append(instruction_file(P / rel, agent, P.name))
        for p in sorted((P / ".cursor/rules").glob("*.md*")):
            files.append(instruction_file(p, "Cursor", P.name))

    # drift: CLAUDE.md vs AGENTS.md in the same scope
    drift = []
    by_scope = {}
    for f in files:
        by_scope.setdefault(f["scope"], {})[Path(f["path"]).name] = f
    for scope, fs in by_scope.items():
        a, b = fs.get("CLAUDE.md"), fs.get("AGENTS.md")
        if a and b and a["_text"].strip() and b["_text"].strip():
            r = difflib.SequenceMatcher(None, a["_text"].splitlines(), b["_text"].splitlines()).ratio()
            drift.append({"scope": scope, "a": a["path"], "b": b["path"], "similarity": round(r * 100)})
    for f in files:
        f.pop("_text")

    # MCP servers
    servers = []

    def add(name, cfg, agent, scope):
        if not isinstance(cfg, dict):
            return
        url = cfg.get("url") or cfg.get("serverUrl")
        servers.append({
            "name": name, "agent": agent, "scope": scope,
            "transport": cfg.get("type") or ("http" if url else "stdio"),
            "target": re.sub(r"[?#].*", "", url) if url else " ".join(
                [Path(str(cfg.get("command", ""))).name] + clean_args(cfg.get("args"))[:4]),
            "env_keys": sorted((cfg.get("env") or {}).keys()),  # names only, never values
            "disabled": bool(cfg.get("disabled")),
        })

    cj = load_json(HOME / ".claude.json")
    for n, c in cj.get("mcpServers", {}).items():
        add(n, c, "Claude Code", "user")
    for proj, v in cj.get("projects", {}).items():
        for n, c in (v.get("mcpServers") or {}).items():
            add(n, c, "Claude Code", Path(proj).name)
    for n, c in load_json(HOME / "Library/Application Support/Claude/claude_desktop_config.json").get("mcpServers", {}).items():
        add(n, c, "Claude Desktop", "user")
    for n, c in load_json(HOME / ".cursor/mcp.json").get("mcpServers", {}).items():
        add(n, c, "Cursor", "user")
    try:
        for n, c in tomllib.loads(read(HOME / ".codex/config.toml")).get("mcp_servers", {}).items():
            add(n, c, "Codex", "user")
    except tomllib.TOMLDecodeError:
        pass
    for proj in projs:
        for n, c in load_json(Path(proj) / ".mcp.json").get("mcpServers", {}).items():
            add(n, c, "Claude Code", Path(proj).name)
        for n, c in load_json(Path(proj) / ".cursor/mcp.json").get("mcpServers", {}).items():
            add(n, c, "Cursor", Path(proj).name)

    settings = load_json(HOME / ".claude/settings.json")
    perms = settings.get("permissions", {})
    other = {
        "Claude Code": {
            "subagents": len(list((HOME / ".claude/agents").glob("*.md"))),
            "commands": len(list((HOME / ".claude/commands").glob("**/*.md"))),
            "hooks": sum(len(v) for v in (settings.get("hooks") or {}).values() if isinstance(v, list)),
            "allow_rules": len(perms.get("allow", [])), "deny_rules": len(perms.get("deny", [])),
            "plugins": sum(1 for v in settings.get("enabledPlugins", {}).values() if v),
        },
        "Codex": {"prompts": len(list((HOME / ".codex/prompts").glob("*.md")))},
    }
    return {"instructions": files, "drift": drift, "mcp": servers, "other": other}


# ---------- running agents, MCP children, dev servers ----------
AGENT_PATTERNS = [
    ("Claude Code", re.compile(r"(^|/)claude(\s|$)|/claude-code/|@anthropic-ai/claude-code")),
    ("Codex", re.compile(r"(^|/)codex(\s|$)|@openai/codex|Codex\.app/Contents/MacOS/Codex(\s|$)")),
    ("Cursor", re.compile(r"Cursor\.app/Contents/MacOS/Cursor(\s|$)|(^|/)cursor-agent(\s|$)")),
    ("Gemini", re.compile(r"(^|/)gemini(\s|$)|@google/gemini-cli")),
]


def sh(p):
    return "'" + str(p).replace("'", "'\\''") + "'"


def run(cmd, timeout=60):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="ignore").stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def processes():
    procs = {}
    for line in run(["ps", "-axww", "-o", "pid=,ppid=,rss=,etime=,args="]).splitlines():
        parts = line.split(None, 4)
        if len(parts) == 5 and parts[0].isdigit():
            procs[int(parts[0])] = {"pid": int(parts[0]), "ppid": int(parts[1]), "rss_kb": int(parts[2]),
                                    "elapsed": parts[3], "args": parts[4]}
    return procs


def agent_of(args):
    for name, rx in AGENT_PATTERNS:
        if rx.search(args):
            return name
    return None


def short_cmd(args):
    words = args.split()
    if not words:
        return args
    words[0] = Path(words[0]).name
    return " ".join(clean_args(words))[:160]


def scan_running():
    procs = processes()
    kids = {}
    for p in procs.values():
        kids.setdefault(p["ppid"], []).append(p["pid"])

    def descendants(pid):
        out, stack = [], list(kids.get(pid, []))
        while stack:
            c = stack.pop()
            out.append(c)
            stack += kids.get(c, [])
        return out

    agents = []
    for p in procs.values():
        name = agent_of(p["args"])
        parent = procs.get(p["ppid"])
        if not name or (parent and agent_of(parent["args"]) == name):
            continue  # count each agent tree once, at its top
        desc = [procs[d] for d in descendants(p["pid"]) if d in procs]
        mcp = [d for d in desc if re.search(r"mcp|modelcontextprotocol|server", d["args"], re.I)
               and not re.search(r"Helper|crashpad", d["args"])]
        cwd = proc_cwds([p["pid"]]).get(p["pid"], "")
        agents.append({
            "agent": name, "pid": p["pid"], "elapsed": p["elapsed"], "cmd": short_cmd(p["args"]),
            "project": Path(cwd).name if cwd else "", "cwd": tilde(cwd),
            "rss_kb": p["rss_kb"], "tree_rss_kb": p["rss_kb"] + sum(d["rss_kb"] for d in desc),
            "children": len(desc),
            "mcp": [{"pid": d["pid"], "cmd": short_cmd(d["args"]), "rss_kb": d["rss_kb"]} for d in mcp],
        })
    agents.sort(key=lambda a: -a["tree_rss_kb"])

    # listening ports owned by processes started from your home folder = dev servers
    listen, pid = {}, None
    for line in run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn"]).splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid:
            port = line.rsplit(":", 1)[-1]
            if port.isdigit():
                listen.setdefault(pid, set()).add(int(port))
    cwds = proc_cwds(list(listen))
    servers = []
    for pid, ports in listen.items():
        cwd = cwds.get(pid, "")
        p = procs.get(pid)
        if not p or not cwd.startswith(str(HOME)) or cwd == str(HOME):
            continue
        owner, cur = None, procs.get(p["ppid"])
        while cur and not owner:  # which agent (if any) started it
            owner = agent_of(cur["args"])
            cur = procs.get(cur["ppid"]) if cur["ppid"] != cur["pid"] else None
        servers.append({"pid": pid, "ports": sorted(ports), "cmd": short_cmd(p["args"]), "project": Path(cwd).name,
                        "cwd": tilde(cwd), "rss_kb": p["rss_kb"], "elapsed": p["elapsed"], "started_by": owner})
    servers.sort(key=lambda s: s["ports"][0])
    return {"agents": agents, "dev_servers": servers, "visible_processes": len(procs)}


def proc_cwds(pids):
    if not pids:
        return {}
    out, pid = {}, None
    for line in run(["lsof", "-a", "-d", "cwd", "-Fn", "-p", ",".join(map(str, pids))]).splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid:
            out[pid] = line[1:]
    return out


# ---------- API keys in plain text ----------
KEY_LINE = re.compile(r"^\s*(?:export\s+|set\s+-gx\s+)?([A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASS)[A-Z0-9_]*)"
                      r"(?:=|\s+)[\"']?([^\"'\s]+)")


def scan_keys():
    found = []
    for f in [".zshenv", ".zshrc", ".zprofile", ".bash_profile", ".bashrc", ".profile", ".config/fish/config.fish", ".env"]:
        for i, line in enumerate(read(HOME / f).splitlines(), 1):
            m = KEY_LINE.match(line)
            if m and not m.group(2).startswith(("$", "`")):  # "$(security find-...)" is the safe pattern
                found.append({"name": m.group(1), "file": "~/" + f, "line": i, "preview": mask(m.group(2))})
    return found


# ---------- storage ----------
def du_kb(path):
    out = run(["nice", "-n", "15", "du", "-sk", str(path)], timeout=600)
    try:
        return int(out.split()[0])
    except (IndexError, ValueError):
        return 0


def storage_plan(projs):
    code_roots = sorted({HOME / Path(p).relative_to(HOME).parts[0] for p in projs
                         if Path(p).is_relative_to(HOME) and len(Path(p).relative_to(HOME).parts) > 1}
                        - {HOME / x for x in ("Documents", "Desktop", "Downloads", "Library")})
    L = HOME / "Library"
    return {
        "Apps": [Path("/Applications"), HOME / "Applications"],
        "Code": code_roots,
        "Developer tools": [L / "Developer", HOME / ".npm", HOME / ".cache", HOME / ".cargo", HOME / ".rustup",
                            HOME / ".gradle", HOME / ".m2", HOME / "go", HOME / ".bun", L / "pnpm",
                            L / "Containers/com.docker.docker", L / "Android"],
        "Agents": [HOME / ".claude", HOME / ".codex", HOME / ".cursor", HOME / ".agents", HOME / ".gemini",
                   HOME / ".copilot", L / "Application Support/Claude", L / "Application Support/Cursor"],
        "Photos": [HOME / "Pictures"],
        "Movies": [HOME / "Movies"],
        "Music": [HOME / "Music"],
        "Documents": [HOME / "Documents", HOME / "Desktop", HOME / "Downloads"],
        "Caches": [L / "Caches"],
        "Trash": [HOME / ".Trash"],
    }


def cleanup_candidates(code_roots):
    items = []
    for root in code_roots:
        for line in run(["find", str(root), "-maxdepth", "6", "-type", "d", "-name", "node_modules", "-prune"],
                        timeout=120).splitlines():
            items.append(("node_modules", Path(line)))
        for name in (".next", "target", "build", "dist", ".turbo", "DerivedData"):
            for line in run(["find", str(root), "-maxdepth", "4", "-type", "d", "-name", name, "-prune",
                             "-not", "-path", "*/node_modules/*"], timeout=120).splitlines():
                items.append(("build output", Path(line)))
    L = HOME / "Library"
    for p, kind in [(L / "Developer/Xcode/DerivedData", "Xcode build data"),
                    (L / "Developer/CoreSimulator/Devices", "iOS simulators"),
                    (L / "Developer/Xcode/iOS DeviceSupport", "Xcode device support"),
                    (HOME / ".claude/projects", "Claude Code history"), (HOME / ".codex/sessions", "Codex history"),
                    (HOME / ".npm/_cacache", "npm cache"), (HOME / ".cache/uv", "uv cache"),
                    (L / "Caches/ms-playwright", "Playwright browsers"), (HOME / ".Trash", "Trash")]:
        if p.exists():
            items.append((kind, p))
    return items


_storage = {"state": "idle", "result": None, "started": None}
_lock = threading.Lock()


def storage_scan():
    projs = projects()
    plan = storage_plan(projs)
    jobs = [(cat, p) for cat, ps in plan.items() for p in ps if p.exists()]
    cands = cleanup_candidates(plan["Code"])
    with ThreadPoolExecutor(6) as ex:
        sizes = list(ex.map(lambda j: du_kb(j[1]), jobs))
        csizes = list(ex.map(lambda c: du_kb(c[1]), cands))
    usage = shutil.disk_usage("/")
    cats = {}
    for (cat, p), kb in zip(jobs, sizes):
        c = cats.setdefault(cat, {"name": cat, "kb": 0, "items": []})
        c["kb"] += kb
        c["items"].append({"path": tilde(p), "kb": kb})
    for c in cats.values():
        c["items"].sort(key=lambda i: -i["kb"])
    used_kb = (usage.total - usage.free) // 1024
    known = sum(c["kb"] for c in cats.values())
    order = list(plan)
    out = sorted(cats.values(), key=lambda c: order.index(c["name"]))
    out.append({"name": "System & other", "kb": max(0, used_kb - known), "items": []})
    cleanup = sorted(({"kind": k, "path": tilde(p), "kb": kb, "modified": mtime(p)}
                      for (k, p), kb in zip(cands, csizes) if kb > 10_240), key=lambda c: -c["kb"])[:40]
    return {"total_kb": usage.total // 1024, "used_kb": used_kb, "free_kb": usage.free // 1024,
            "categories": out, "cleanup": cleanup, "scanned_at": int(time.time())}


def storage(rescan=False):
    with _lock:
        fresh = _storage["result"] and time.time() - _storage["result"]["scanned_at"] < STORAGE_TTL
        if _storage["state"] != "scanning" and (rescan or not fresh):
            _storage.update(state="scanning", started=int(time.time()))
            threading.Thread(target=_storage_worker, daemon=True).start()
        return {"state": _storage["state"], "started": _storage["started"], **(_storage["result"] or {})}


def _storage_worker():
    try:
        res = storage_scan()
        with _lock:
            _storage.update(state="ready", result=res)
    except Exception as e:  # keep the server alive; show the error in the page
        with _lock:
            _storage.update(state="error: " + str(e))


_usage = {"counts": None, "at": 0}


def _usage_worker():
    _usage.update(counts=claude_skill_usage(), at=int(time.time()))


# ---------- server ----------
def snapshot():
    projs = projects()
    return {
        "generated_at": int(time.time()),
        "home": str(HOME),
        "projects": [tilde(p) for p in projs],
        "skills": scan_skills(projs, _usage["counts"]),
        "usage_ready": _usage["counts"] is not None,
        "setup": scan_setup(projs),
        "running": scan_running(),
        "keys": scan_keys(),
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/data":
            return self.json(snapshot())
        if path == "/api/storage":
            return self.json(storage(rescan="rescan=1" in self.path))
        self.send(404, b"not found", "text/plain")

    def json(self, obj):
        self.send(200, json.dumps(obj).encode(), "application/json")

    def send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def check():
    """Self-check for the parsing logic that is easy to break."""
    assert frontmatter("---\nname: a\ndescription: >\n  hello\n  world\n---\nbody") == {"name": "a", "description": "hello world"}
    assert frontmatter("no front matter") == {}
    assert KEY_LINE.match('export OPENAI_API_KEY="sk-proj-abc123"').group(1) == "OPENAI_API_KEY"
    assert KEY_LINE.match("export PATH=/usr/bin") is None
    assert clean_args(["-y", "pkg", "--api-key", "abc", "TOKEN=xyz12345", "sk-live-123"]) == \
        ["-y", "pkg", "--api-key", "••••", "TOKEN=xyz1…(8 chars)", "sk-l…(11 chars)"]
    assert agent_of("/opt/homebrew/bin/claude --resume") == "Claude Code"
    assert agent_of("/Applications/Claude.app/Contents/MacOS/Claude") is None
    assert agent_of("node /usr/local/bin/codex") == "Codex"
    print("ok")


if __name__ == "__main__":
    if "--check" in sys.argv:
        check(); sys.exit()
    threading.Thread(target=_usage_worker, daemon=True).start()
    storage()  # start the disk scan right away
    print(f"Agent Desk on http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
