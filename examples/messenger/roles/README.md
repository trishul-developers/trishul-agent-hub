# Messenger role templates

Starting points for `role_define(project, name, instructions, manage)`. A controlling session copies them, edits them for its team, and defines them in the hub. The hub stores the text and returns it to every session that joins the role. It does not interpret it.

| File | Role | `manage` |
|---|---|---|
| `orchestrator.md` | Plans, delegates (to hub participants or its own native subagents), asks for reviews, decides | yes |
| `implementor.md` | Implements what it is asked to, in the worktree it is given | no |
| `reviewer.md` | Reviews an exact revision and replies with findings; never edits | no |
| `advisor.md` | Answers design or architecture questions, possibly from another project | no |

## Opening prompts (pasted once by the owner)

Orchestrator chat:

> Use the `hub` MCP tools. Register project `<dir>` if needed, define the roles from `examples/messenger/roles/` (orchestrator with manage), join as `orchestrator`, and follow your role instructions.

Any other chat:

> Use the `hub` MCP tools. Join project `<dir>` as role `<role>` and follow the instructions it returns. If the role does not exist yet, wait one minute and try again.
