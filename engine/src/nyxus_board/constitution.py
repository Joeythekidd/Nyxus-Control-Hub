"""The 12 curated house rules and default configurable registries."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CuratedRule:
    rule_number: int
    category: str
    title: str
    body: str
    enforcement: str  # "hard" or "policy"


CURATED_HOUSE_RULES: tuple[CuratedRule, ...] = (
    CuratedRule(
        rule_number=1,
        category="governance",
        title="Single Canonical Source of Truth",
        body=(
            "Every project has one board (board.db + auto-rendered read-only snapshots). "
            "Never invent competing todo files or pull tasks from archived trackers. "
            "Only work belonging to the active project scope goes on its board."
        ),
        enforcement="hard",
    ),
    CuratedRule(
        rule_number=2,
        category="governance",
        title="One Signed-In Head Agent Only",
        body=(
            "A session must sign in with its session ID to hold the Head lease "
            "(20m default TTL, automatic heartbeat renewal on board commands/MCP calls, "
            "auto-expire on missed heartbeat). Only one active Head per project at a time. "
            "Only the Head marks tasks done, lands code, pushes remotes, or updates project rules. "
            "Workers operate strictly inside their assigned ticket and worktree. "
            "Force takeover (--force-owner) is restricted strictly to interactive Owner TTY use."
        ),
        enforcement="hard",
    ),
    CuratedRule(
        rule_number=3,
        category="governance",
        title="Strict Three-Party Two-Stage Verification Gate & 2-Strike Escalation",
        body=(
            "Nothing lands or gets marked DONE without: (Stage 1) an independent Verifier "
            "(agent_id differing from BOTH Builder and Head) inspecting the diff and running "
            "real checks, followed by (Stage 2) the active Head independently verifying the diff "
            "and live impact. Only an explicit Owner TTY override token can waive 3-party separation "
            "for trivial doc edits. On Fail #1, fix and restart the full chain. On Fail #2, lock out "
            "the previous builder agent and model tier and escalate up the tier ladder without "
            "auto-escalating into or out of specialist tags."
        ),
        enforcement="hard",
    ),
    CuratedRule(
        rule_number=4,
        category="governance",
        title="Right Model Per Job & Specialist Isolation",
        body=(
            "Every task carries an explicit model tier on the configurable ladder "
            "(fast < mid < flagship) plus an optional specialist lock tag (e.g., fable) that is "
            "never auto-escalated into or out of without Owner approval. Head is a signed-in role, "
            "not a model tier. Stop any looping or stalled worker immediately."
        ),
        enforcement="hard",
    ),
    CuratedRule(
        rule_number=5,
        category="safety",
        title="No Deletions Without Explicit Owner OK",
        body=(
            "Never delete user files, backups, or branches without explicit per-item Owner "
            "approval (minted via interactive Owner TTY unlock token). Archive with a restore path instead."
        ),
        enforcement="hard",
    ),
    CuratedRule(
        rule_number=6,
        category="safety",
        title="Hard Path & Project Locks",
        body=(
            "Locked zones enforced per-project and globally by the board (e.g., [LOCK: DESIGN], "
            "[LOCK: SECRETS], [LOCK: PERSONAL], [LOCK: SYSTEM]) cannot be edited unless explicitly "
            "unlocked by the Owner. [LOCK: SYSTEM] zones additionally require a flagship model tier."
        ),
        enforcement="hard",
    ),
    CuratedRule(
        rule_number=7,
        category="safety",
        title="Zero Silent sudo, Zero Polkit Popups, Reversible Root Changes",
        body=(
            "Workers never run sudo, pkexec, firewall-cmd, nmcli, or systemctl start/stop. "
            "High-risk root/security changes must be staged as SHA-256-pinned scripts supporting "
            "--dry-run, --apply, and --undo for Owner review and manual execution."
        ),
        enforcement="hard",
    ),
    CuratedRule(
        rule_number=8,
        category="safety",
        title="Safe Process & Live-Desktop Hygiene",
        body=(
            "Never pkill/killall/pgrep -f by name; only kill an exact PID you captured yourself. "
            "Never edit live running shell files directly or inject audio/windows/input on the live "
            "desktop; prove changes in isolated worktrees and restart via the project's configured "
            "restart command while unlocked."
        ),
        enforcement="policy",
    ),
    CuratedRule(
        rule_number=9,
        category="verification",
        title="Verify Reality Before Queuing or Reporting",
        body=(
            "Check actual files, git history, branches, and live machine state before creating a "
            "task or claiming something is missing or done. Close already-finished or superseded "
            "items immediately with concrete evidence."
        ),
        enforcement="hard",
    ),
    CuratedRule(
        rule_number=10,
        category="verification",
        title="Proof By Real Use & Zero Hidden Failures",
        body=(
            "Never ship below target or accept 'it looks right in code.' Prove every verdict with "
            "real command/test execution and measured output. Never suppress stderr (e.g. 2>/dev/null) "
            "on a check reported as passing."
        ),
        enforcement="hard",
    ),
    CuratedRule(
        rule_number=11,
        category="verification",
        title="Nothing Minimal (Full-Depth Features)",
        body=(
            "First-party features ship complete, honest, and useful with no dead buttons, "
            "fake progress bars, or placeholder stubs left behind."
        ),
        enforcement="policy",
    ),
    CuratedRule(
        rule_number=12,
        category="hygiene",
        title="Atomic Land & 3-Way Sync (Durable Paths & 12-Hour Time)",
        body=(
            "Verify git ancestry (git merge-base --is-ancestor) before every merge so stale "
            "branches never revert newer work. Sync Live -> Local -> GitHub (passing configured "
            "project gates) and update the board in the same turn. Keep notes/scratch in persistent "
            "project state directories (not /tmp), and always display times in 12-hour AM/PM format."
        ),
        enforcement="hard",
    ),
)


@dataclass(frozen=True)
class DefaultModelMapping:
    pattern: str
    tier: str
    priority: int
    notes: str


DEFAULT_MODEL_MAPPINGS: tuple[DefaultModelMapping, ...] = (
    # Flagship tier (rank 3)
    DefaultModelMapping("opus", "flagship", 300, "Anthropic Claude Opus family"),
    DefaultModelMapping("o3", "flagship", 290, "OpenAI o3 reasoning family"),
    DefaultModelMapping("o1", "flagship", 290, "OpenAI o1 reasoning family"),
    # Fast tier (rank 1)
    DefaultModelMapping("flash", "fast", 260, "Gemini Flash / Flash Lite family"),
    DefaultModelMapping("hydrogen", "fast", 260, "Hydrogen fast tier"),
    DefaultModelMapping("haiku", "fast", 260, "Anthropic Claude Haiku family"),
    DefaultModelMapping("ollama", "fast", 250, "Local Ollama models"),
    DefaultModelMapping("llama", "fast", 230, "Local Llama models"),
    DefaultModelMapping("qwen", "fast", 230, "Local Qwen models"),
    DefaultModelMapping("mistral", "fast", 230, "Local Mistral models"),
    DefaultModelMapping("mini", "fast", 220, "Compact mini models"),
    # Mid tier (rank 2)
    DefaultModelMapping("neon", "mid", 210, "Gemini Neon mid tier"),
    DefaultModelMapping("carbon", "mid", 210, "Carbon mid tier"),
    DefaultModelMapping("sonnet", "mid", 210, "Anthropic Claude Sonnet family"),
    DefaultModelMapping("grok", "mid", 210, "xAI Grok models"),
    DefaultModelMapping("codex", "mid", 210, "OpenAI Codex models"),
    DefaultModelMapping("gpt-5", "mid", 200, "OpenAI GPT-5 standard family"),
    DefaultModelMapping("pro", "mid", 150, "Standard Pro tier models"),
)
