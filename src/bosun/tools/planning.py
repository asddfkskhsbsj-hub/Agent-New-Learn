"""Planning tools: todo_write (task list) and exit_plan_mode (plan approval gate)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from bosun.core.events import TodosUpdated
from bosun.core.permissions import ApprovalRequest, Decision, PermissionCheck
from bosun.tools.base import Tool, ToolContext, ToolResult, error


class TodoItem(BaseModel):
    content: str = Field(description="Imperative description, e.g. 'Run the test suite'.")
    status: Literal["pending", "in_progress", "completed"]
    active_form: str | None = Field(
        None, description="Present-continuous form shown while in progress, e.g. 'Running the test suite'."
    )


class TodoWriteInput(BaseModel):
    todos: list[TodoItem] = Field(description="The complete, updated todo list (replaces the previous one).")


class TodoWrite(Tool):
    name = "todo_write"
    description = (
        "Create or update the task list for the current work. Use it for tasks with three or more steps, when "
        "the user gives several requirements, or when new subtasks appear along the way; skip it for a single "
        "trivial step. Always send the whole list. Keep exactly one item in_progress, and mark each item "
        "completed as soon as it is done (not in batches). The user sees this list."
    )
    Input = TodoWriteInput
    read_only = True  # only touches session state

    @property
    def concurrency_safe(self) -> bool:
        return False

    def label(self, args: TodoWriteInput) -> str:
        done = sum(t.status == "completed" for t in args.todos)
        return f"todo_write({done}/{len(args.todos)} done)"

    async def run(self, args: TodoWriteInput, ctx: ToolContext) -> ToolResult:
        todos = [t.model_dump(exclude_none=True) for t in args.todos]
        ctx.session.state["todos"] = todos
        ctx.session.state["todo_iter"] = ctx.session.state.get("iter_count", 0)
        ctx.emit(TodosUpdated(todos))
        counts = {s: sum(t["status"] == s for t in todos) for s in ("pending", "in_progress", "completed")}
        note = ""
        if counts["in_progress"] > 1:
            note = " Note: more than one item is in_progress; keep exactly one active."
        elif counts["in_progress"] == 0 and counts["pending"]:
            note = " Mark the item you start next as in_progress."
        summary = f"{counts['completed']}/{len(todos)} done"
        return ToolResult(
            f"Todo list updated: {counts['pending']} pending, {counts['in_progress']} in progress, "
            f"{counts['completed']} completed.{note}",
            summary=summary,
        )


class ExitPlanInput(BaseModel):
    plan: str = Field(
        description="The plan in Markdown: concrete steps, the files you will change, and how you "
        "will verify the result."
    )


class ExitPlanMode(Tool):
    name = "exit_plan_mode"
    description = (
        "In plan mode, present your implementation plan to the user for approval. Call it once your research is "
        "done and the plan is concrete. Only use it when plan mode is active."
    )
    Input = ExitPlanInput
    plan_safe = True

    def permission(self, args: ExitPlanInput, ctx: ToolContext) -> PermissionCheck:
        return PermissionCheck(Decision.ALLOW)  # the plan review itself happens in run()

    def label(self, args: ExitPlanInput) -> str:
        return "exit_plan_mode()"

    async def run(self, args: ExitPlanInput, ctx: ToolContext) -> ToolResult:
        if ctx.permissions.mode != "plan":
            return ToolResult("Plan mode is not active; proceed with the task.", summary="not in plan mode")
        if ctx.approve is None:
            return error("Plan review needs an interactive user. Present the plan in your reply instead.")
        resp = await ctx.approve(
            ApprovalRequest(
                tool_name=self.name,
                label="Plan",
                title="Ready to proceed with this plan?",
                detail=args.plan,
                kind="plan",
            )
        )
        if resp.choice == "deny":
            fb = resp.feedback or "(no details given)"
            return ToolResult(
                f"The user wants changes to the plan: {fb}\nStay in plan mode, revise the plan, and present it again "
                "with exit_plan_mode.",
                summary="plan sent back",
            )
        mode = resp.mode or "default"
        ctx.permissions.set_mode(mode)
        return ToolResult(
            f"The user approved the plan. Permission mode is now '{mode}'. Proceed with the implementation, "
            "tracking progress with todo_write.",
            summary=f"plan approved ({mode})",
        )
