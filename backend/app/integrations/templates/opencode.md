### OpenCode

- Use `source_agent` `opencode`.
- MemSync installs no OpenCode hooks or plugins, so no context is injected and
  no activity is recorded automatically. After a significant task, also call
  `record_event` with `agent` `opencode` and `event_type` `task_completed`.
