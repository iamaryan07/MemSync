"""Timeouts (seconds) MemSync installs for each agent hook.

Kept free of imports: the hook process reads this at start-up, where loading the
integration package (and with it the MCP SDK) would eat into short budgets.
"""

CLAUDE_HOOK_TIMEOUTS = {
    "SessionStart": 15,
    "PostToolUse": 10,
    "PostToolUseFailure": 10,
    "Stop": 15,
    "SessionEnd": 10,
}
CODEX_HOOK_TIMEOUTS = {
    "SessionStart": 15,
    "PostToolUse": 10,
    "Stop": 15,
    # Codex caps SessionEnd hook timeouts at 3 seconds (default 1 second).
    "SessionEnd": 3,
}
