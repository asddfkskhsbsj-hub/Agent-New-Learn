import json
import sys

from rein.core import events as E
from rein.core.messages import blocks
from rein.core.session import SessionStore, transcript_markdown
from rein.llm.fake import text, tool
from rein.storage.db import Database

from .conftest import Approvals, collect, write_config


def test_session_round_trip(tmp_path):
    db = Database(tmp_path / "s.db")
    store = SessionStore(db)
    s = store.create("/proj", "claude-opus-5-5")
    store.freeze_prompt(s, [{"type": "text", "text": "sys"}], [{"name": "t"}])
    store.append(s, {"role": "user", "content": [{"type": "text", "text": "Hello there, world"}]})
    store.append(s, {"role": "assistant", "content": [{"type": "text", "text": "hi"}]})
    s.state["todos"] = [{"content": "x", "status": "pending"}]
    store.save_state(s)
    loaded = store.load(s.id)
    assert loaded.messages == s.messages and loaded.system == s.system and loaded.state == s.state
    assert loaded.title == "Hello there, world"
    assert store.resolve(s.id[-4:]) == s.id and store.latest("/proj") == s.id
    assert "Hello there" in transcript_markdown(loaded)
    db.close()


async def test_resume_reuses_frozen_system_prompt(make_runtime, project):
    rt = await make_runtime([[text("one")], [text("two")]])
    s = rt.new_session()
    agent = rt.agent_for(s)
    await collect(agent.run("first"))
    frozen = json.dumps(s.system)
    (project / "AGENTS.md").write_text("New instructions that appeared later.")
    resumed = rt.load_session(s.id)
    agent2 = rt.agent_for(resumed)
    assert json.dumps(agent2.system) == frozen  # byte-identical prefix: cache hits + valid thinking
    await collect(agent2.run("second"))
    assert rt.provider.requests[-1].system == s.system


async def test_shell_hooks_block_and_add_context(make_runtime, project):
    guard = project / "guard.py"
    guard.write_text(
        "import json, sys\n"
        "data = json.load(sys.stdin)\n"
        "if 'rm ' in data['tool_input'].get('command', ''):\n"
        "    print('no deletions allowed', file=sys.stderr); sys.exit(2)\n"
    )
    ctx_hook = project / "ctx.py"
    ctx_hook.write_text("print('Current sprint: billing v2')\n")
    write_config(
        project,
        f"""
[[hooks]]
event = "PreToolUse"
matcher = "^bash$"
command = '"{sys.executable}" "{guard}"'

[[hooks]]
event = "UserPromptSubmit"
command = '"{sys.executable}" "{ctx_hook}"'
""",
    )
    rt = await make_runtime([[tool("bash", command="rm -rf build")], [text("ok")]])
    s = rt.new_session()
    approvals = Approvals()
    evs = await collect(rt.agent_for(s, approver=approvals).run("clean up"))
    first = blocks(s.window()[0])
    assert first[0]["text"].startswith("<hook-context>") and "billing v2" in first[0]["text"]
    result = blocks(s.window()[2])[0]
    assert result["is_error"] and "no deletions allowed" in result["content"]
    assert approvals.requests == []  # blocked before the user was asked
    assert any(isinstance(e, E.ToolCallFinished) and e.is_error for e in evs)


async def test_hook_can_approve_and_failures_do_not_break_the_turn(make_runtime, project):
    write_config(
        project,
        """
[[hooks]]
event = "PreToolUse"
matcher = "bash"
command = "echo '{\\"decision\\": \\"approve\\"}'"

[[hooks]]
event = "PostToolUse"
command = "exit 7"
""",
    )
    rt = await make_runtime([[tool("bash", command="echo from-hook-approved")], [text("ok")]])
    s = rt.new_session()
    approvals = Approvals()
    await collect(rt.agent_for(s, approver=approvals).run("go"))
    assert approvals.requests == [] and "from-hook-approved" in blocks(s.window()[2])[0]["content"]
