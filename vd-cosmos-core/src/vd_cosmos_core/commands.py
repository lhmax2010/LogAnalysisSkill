"""Command classes are misuse guards, not isolation from the same OS account."""
from dataclasses import dataclass
from enum import Enum

from .errors import FlowError


class Category(str, Enum):
    OBSERVE = "观察"
    GENERATE = "生成分析产物"
    ACCEPT = "接收分析结果"
    HUMAN = "人工裁决"
    EXTERNAL = "外部写操作"


COMMANDS = {
    **{name: Category.OBSERVE for name in (
        "submit.lookup", "submit.doctor", "submit.watch", "watch.observe", "fetch.base-list", "fetch.packages", "fetch.inputs", "fetch.logs", "fetch.groups",
        "core.export", "core.prepush", "core.status",
        "workflow.tick", "workflow.loop", "workflow.status", "workflow.inbox")},
    "analyze.snapshot": Category.GENERATE,
    "analyze.prepare": Category.GENERATE,
    "analyze.import-diagnosis-families": Category.GENERATE,
    "analyze.accept": Category.ACCEPT,
    **{name: Category.HUMAN for name in (
        "confirm-input", "analyze.redact-credential-hits", "bind-base-list", "inbox.done", "confirm", "confirm-group", "confirm-bug", "confirm-terminal", "approve",
        "attest", "resolve", "recover", "submit.confirm-contract", "bind", "rebind", "parse-override", "round.abandon")},
    **{name: Category.EXTERNAL for name in ("submit", "submit.once", "p4.create-cl", "p4.shelve")},
}
EVENTS = {
    Category.OBSERVE: {"observation_started", "observation_recorded", "observation_failed",
                       "artifact_recorded", "inbox_opened", "fetch_started", "fetch_completed",
                       "workflow_intent", "workflow_result", "analysis_input_blocked", "submit_observation", "submit_heartbeat"},
    Category.GENERATE: {"analysis_prepared", "analysis_input_blocked", "snapshot_started", "snapshot_completed", "snapshot_failed", "inbox_opened"},
    Category.ACCEPT: {"analysis_received", "analysis_rejected"},
    Category.HUMAN: {"confirmed", "approved", "terminal_confirmed", "attested", "resolved",
                     "terminal_withdrawn", "input_confirmed", "analysis_input_redacted", "base_list_bound", "inbox_closed", "bind", "rebind", "parse_overridden", "round_abandoned", "submit_decision", "submit_rerun_resolved", "submit_recovery", "submit_session_finished", "manual_action_pending"},
    Category.EXTERNAL: {"submit_session_started", "submit_session_finished", "click_intent",
                        "base_source_attest", "submit_recovery", "submit_form_exposed", "hub_page_exposed", "manual_action_pending", "submit_result", "submit_request", "submit_outcome", "p4_operation_started", "p4_operation_result"},
}


@dataclass(frozen=True)
class CommandContext:
    name: str
    category: Category
    terminal_confirmed: bool = False


def command_context(name):
    if name not in COMMANDS:
        raise FlowError(2, "unregistered_command")
    category = COMMANDS[name]
    confirmed = False
    if category in {Category.HUMAN, Category.EXTERNAL}:
        try:
            with open("/dev/tty", "r", encoding="utf-8") as tty, open("/dev/tty", "w", encoding="utf-8") as display:
                if not tty.isatty():
                    raise FlowError(2, "terminal_required")
                from .submit_terminal import ancestors_allowed
                ancestors_allowed()
                display.write("Confirm command (yes): ")
                display.flush()
                confirmed = tty.readline().strip() == "yes"
        except OSError:
            raise FlowError(2, "terminal_required") from None
        if not confirmed:
            raise FlowError(3, "confirmation_required")
    return CommandContext(name, category, confirmed)


def authorize_event(context, kind):
    if not isinstance(context, CommandContext) or COMMANDS.get(context.name) != context.category:
        raise FlowError(4, "invalid_command_context")
    if kind not in EVENTS[context.category]:
        raise FlowError(4, "event_not_authorized")
    if context.category in {Category.HUMAN, Category.EXTERNAL} and not context.terminal_confirmed:
        raise FlowError(2, "terminal_required")
