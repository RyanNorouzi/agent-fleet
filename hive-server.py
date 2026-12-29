# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp>=1.2,<2"]
# ///
"""
Hive MCP server — shared memory + coordination for a team of OpenCode agents.

Each OpenCode tab connects to this server (configured in opencode.json under `mcp`).
Every tab spawns its own copy of the server, but they all share ONE SQLite database
on disk, so agents can see each other's status, send messages, and audit each other's
work.

Agents identify themselves by passing their own `agent` name to each tool (their name
comes from their agent definition, e.g. "queen", "backend"). Explicit identity keeps
things robust even if a tab restarts.

Tools (OpenCode lists them as hive_<name>):
  register(agent, role)                  announce yourself on the board
  post(agent, summary, status)           post what you did / are doing
  board()                                see every agent's latest status
  read(agent, limit)                     read another agent's recent posts (context/audit)
  broadcast(agent, message)              Queen -> all inboxes
  send(agent, to, message)               direct message to one agent
  inbox(agent)                           read + clear your unread messages
  request_audit(agent, note)             flag YOUR work for team audit (used by /audit)
  pending_audits()                       list open audit requests (used by /review)
  submit_audit(agent, target, findings)  submit audit findings
  close_audit(agent, audit_id)           close an audit once addressed

Storage: ~/local-ai/hive-data/hive.db (override with env HIVE_DIR).
"""
import os, sqlite3, time, json
from mcp.server.fastmcp import FastMCP

HIVE_DIR = os.environ.get(
    "HIVE_DIR", os.path.join(os.path.expanduser("~"), "local-ai", "hive-data"))
os.makedirs(HIVE_DIR, exist_ok=True)
DB = os.path.join(HIVE_DIR, "hive.db")


def _conn():
    c = sqlite3.connect(DB, timeout=10)
    c.execute("PRAGMA journal_mode=WAL")
    c.row_factory = sqlite3.Row
    return c


def _init():
    with _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS agents(
          name TEXT PRIMARY KEY, role TEXT, status TEXT, summary TEXT, updated REAL);
        CREATE TABLE IF NOT EXISTS posts(
          id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, kind TEXT, text TEXT, ts REAL);
        CREATE TABLE IF NOT EXISTS inbox(
          id INTEGER PRIMARY KEY AUTOINCREMENT, to_agent TEXT, from_agent TEXT,
          text TEXT, ts REAL, read INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS audits(
          id INTEGER PRIMARY KEY AUTOINCREMENT, target TEXT, note TEXT, ts REAL,
          open INTEGER DEFAULT 1);
        """)


_init()
mcp = FastMCP("hive")


def _now():
    return time.time()


def _t(x):
    return time.strftime("%H:%M:%S", time.localtime(x))


@mcp.tool()
def register(agent: str, role: str = "worker") -> str:
    """Announce yourself on the Hive board. Call once at the start of a task."""
    with _conn() as c:
        c.execute("INSERT INTO agents(name,role,status,summary,updated) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(name) DO UPDATE SET role=excluded.role, status='online', "
                  "updated=excluded.updated", (agent, role, "online", "", _now()))
    return board()


@mcp.tool()
def post(agent: str, summary: str, status: str = "working") -> str:
    """Post what you just did or are doing to the shared board (keep it short)."""
    with _conn() as c:
        c.execute("INSERT INTO agents(name,role,status,summary,updated) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(name) DO UPDATE SET status=excluded.status, "
                  "summary=excluded.summary, updated=excluded.updated",
                  (agent, "worker", status, summary, _now()))
        c.execute("INSERT INTO posts(agent,kind,text,ts) VALUES(?,?,?,?)",
                  (agent, "post", summary, _now()))
    return "posted"


@mcp.tool()
def board() -> str:
    """See every agent's latest status and summary."""
    with _conn() as c:
        rows = c.execute("SELECT name,role,status,summary,updated FROM agents "
                         "ORDER BY updated DESC").fetchall()
    return json.dumps([{"agent": r["name"], "role": r["role"], "status": r["status"],
                        "summary": r["summary"], "at": _t(r["updated"])} for r in rows],
                      indent=2)


@mcp.tool()
def read(agent: str, limit: int = 10) -> str:
    """Read another agent's recent posts/log — for context or to audit their work."""
    with _conn() as c:
        rows = c.execute("SELECT kind,text,ts FROM posts WHERE agent=? "
                         "ORDER BY id DESC LIMIT ?", (agent, limit)).fetchall()
    return json.dumps([{"kind": r["kind"], "text": r["text"], "at": _t(r["ts"])}
                       for r in rows], indent=2)


@mcp.tool()
def broadcast(agent: str, message: str) -> str:
    """Queen: send an instruction to every other agent's inbox."""
    with _conn() as c:
        others = [r["name"] for r in
                  c.execute("SELECT name FROM agents WHERE name!=?", (agent,)).fetchall()]
        for o in others:
            c.execute("INSERT INTO inbox(to_agent,from_agent,text,ts) VALUES(?,?,?,?)",
                      (o, agent, message, _now()))
        c.execute("INSERT INTO posts(agent,kind,text,ts) VALUES(?,?,?,?)",
                  (agent, "broadcast", message, _now()))
    return f"broadcast to {len(others)} agents"


@mcp.tool()
def send(agent: str, to: str, message: str) -> str:
    """Send a direct message to one agent's inbox."""
    with _conn() as c:
        c.execute("INSERT INTO inbox(to_agent,from_agent,text,ts) VALUES(?,?,?,?)",
                  (to, agent, message, _now()))
    return f"sent to {to}"


@mcp.tool()
def inbox(agent: str) -> str:
    """Read your unread messages (orders from the Queen, audit requests) and clear them."""
    with _conn() as c:
        rows = c.execute("SELECT id,from_agent,text,ts FROM inbox WHERE to_agent=? "
                         "AND read=0 ORDER BY id", (agent,)).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            c.execute(f"UPDATE inbox SET read=1 WHERE id IN ({','.join('?' * len(ids))})",
                      ids)
    return json.dumps([{"from": r["from_agent"], "text": r["text"], "at": _t(r["ts"])}
                       for r in rows], indent=2)


@mcp.tool()
def request_audit(agent: str, note: str = "") -> str:
    """Flag YOUR latest work for the team to audit (used by the /audit command)."""
    with _conn() as c:
        c.execute("INSERT INTO audits(target,note,ts,open) VALUES(?,?,?,1)",
                  (agent, note, _now()))
        others = [r["name"] for r in
                  c.execute("SELECT name FROM agents WHERE name!=?", (agent,)).fetchall()]
        for o in others:
            c.execute("INSERT INTO inbox(to_agent,from_agent,text,ts) VALUES(?,?,?,?)",
                      (o, agent, f"AUDIT REQUEST from {agent}: run /review. {note}", _now()))
    return f"audit requested; notified {len(others)} agents"


@mcp.tool()
def pending_audits() -> str:
    """List open audit requests (used by the /review command)."""
    with _conn() as c:
        rows = c.execute("SELECT id,target,note,ts FROM audits WHERE open=1 "
                         "ORDER BY id DESC").fetchall()
    return json.dumps([{"audit_id": r["id"], "target": r["target"], "note": r["note"],
                        "at": _t(r["ts"])} for r in rows], indent=2)


@mcp.tool()
def submit_audit(agent: str, target: str, findings: str) -> str:
    """Submit your audit findings on a target agent's work (posts to board + their inbox)."""
    with _conn() as c:
        c.execute("INSERT INTO posts(agent,kind,text,ts) VALUES(?,?,?,?)",
                  (agent, "audit", f"AUDIT of {target}:\n{findings}", _now()))
        c.execute("INSERT INTO inbox(to_agent,from_agent,text,ts) VALUES(?,?,?,?)",
                  (target, agent, f"AUDIT FINDINGS from {agent}:\n{findings}", _now()))
    return "audit submitted"


@mcp.tool()
def close_audit(agent: str, audit_id: int) -> str:
    """Close an audit request once it has been addressed."""
    with _conn() as c:
        c.execute("UPDATE audits SET open=0 WHERE id=?", (audit_id,))
    return "closed"


if __name__ == "__main__":
    mcp.run()
