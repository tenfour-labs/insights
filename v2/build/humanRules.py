"""The one place that decides which events count as Darrell's own words.

Version 2 (2026-11-10), rewritten after an independent review of version 1 found
machine-written text counted as his, queued prompts and dialog answers missed,
and one field doing two jobs. Status of every rule: DRAFT, not approved by Darrell.
docs/rulesToJudge.md shows what each rule did to the data.

Readers decide three things this file depends on: `role`, `kind`, and
`is_subagent`. Everything else is decided here, by rules that each have an id
and a plain description (RULES at the bottom).

Output per candidate event:
  author      who wrote the text: darrell | notDarrell | unsure
              notDarrell = a tool, a timer, another agent, or the app itself.
  signal      what kind of act it was:
                prompt, queuedPrompt (typed while the model was working), command,
                dialogAnswer, toolRejection, permissionDecision, interrupt, undo,
                feedback, standingInstruction, chosenDocument (a file he uploaded;
                who wrote it is unknown), promptHistory, attachmentOnly, blank, none
  modality    text (typed or dictated; most sources do not say which) | voice | dictation
  via         direct | relay (sent through Telegram, Discord, or Slack)
  rule        id of the rule that decided the event
  text_typed  the text with machine-inserted spans removed
  pasted      text of <pasted_content> blocks taken out of text_typed. A paste can be his
              own words (dictation arrives this way) or copied material; nothing says which.
  removed     list of {rule, start, end} ranges taken out of text_raw

Whether a row is a second copy of something already counted is a separate question.
buildWarehouse.py answers it in the `copy_of` column, so `author` means one thing.
"""
import json, re

S = re.S

# ---- span rules: machine-inserted blocks inside an otherwise human message ----
# (id, products or None for all, compiled pattern)
SPAN_RULES = [
    ("span.systemReminder", None, re.compile(r"<system-reminder>.*?</system-reminder>\s*", S)),
    ("span.taskNotification", None, re.compile(r"<task-notification>.*?</task-notification>\s*", S)),
    ("span.agentMessage", None, re.compile(r"<(teammate-message|agent-message|cross-session-message)\b.*?</\1>\s*", S)),
    ("span.localCommandOutput", None, re.compile(r"<local-command-(stdout|stderr)>.*?</local-command-\1>\s*", S)),
    ("span.localCommandCaveat", None, re.compile(r"<local-command-caveat>.*?</local-command-caveat>\s*", S)),
    ("span.shellEcho", None, re.compile(r"<(bash-stdout|bash-stderr)>.*?</\1>\s*", S)),
    ("span.ideContext", None, re.compile(r"<ide[_-](context|opened_file|selection)>.*?</ide[_-]\1>\s*", S)),
    ("span.environmentContext", None, re.compile(r"<environment_context>.*?</environment_context>\s*", S)),
    ("span.userInstructionsEnvelope", None, re.compile(r"<user_instructions>.*?</user_instructions>\s*", S)),
    ("span.agentsMdBody", None, re.compile(r"#\s*AGENTS\.md instructions[^\n]*\n\s*<INSTRUCTIONS>.*?</INSTRUCTIONS>\s*", S)),
    ("span.gatewayContext", None, re.compile(r"<(autonomy-scope|memory-context|maintenance-policy)\b.*?</\1>\s*", S)),
    ("span.appInstructionBlocks", None, re.compile(
        r"<(apps_instructions|skills_instructions|plugins_instructions|in-app-browser-context|recommended_plugins)\b.*?</\1>\s*", S)),
    ("span.othersArtifactContent", None, re.compile(
        r"<artifact-content-authored-by-others\b.*?</artifact-content-authored-by-others>\s*", S)),
    ("span.uploadedFilesBlock", None, re.compile(r"<uploaded_files>.*?</uploaded_files>\s*", S)),
    ("span.codexExternalBlocks", ("codex",), re.compile(r"<(external_[a-z0-9_]+|hook_prompt)\b.*?</\1>\s*", S)),
    ("span.imageMarker", ("codex", "claudeCode", "cowork", "hermes", "dsh"), re.compile(r"</?image(?:\s+name=\[[^\]]*\])?[^>]*>\s*")),
    ("span.editorContextBlocks", ("cursor", "grokCli", "geminiCli"), re.compile(
        r"<(user_info|open_and_recently_viewed_files|project_layout|git_status|session_context|attached_files"
        r"|additional_data|rules|agent_requestable_workspace_rules|agent_skills|mcp_instructions|system_reminder"
        r"|agent_transcripts|manually_attached_skills|external_links|cursor_commands|mcp_file_system"
        r"|mcp_file_system_servers)\b.*?</\1>\s*", S)),
    ("span.additionalMetadata", ("antigravity", "antigravityCli", "antigravityIde"), re.compile(
        r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>\s*", S | re.I)),
    ("span.userSettingsChange", ("antigravity", "antigravityCli", "antigravityIde"), re.compile(
        r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>\s*", S | re.I)),
    ("span.voiceInstructions", ("antigravity", "antigravityCli", "antigravityIde"), re.compile(
        r"<voice_instructions>.*?</voice_instructions>\s*", S | re.I)),
    ("span.skillBody", ("antigravity", "antigravityCli", "antigravityIde"), re.compile(
        r"<SKILL>.*?</SKILL>\s*", S | re.I)),
]
PASTED_RE = re.compile(r"<pasted_content\b[^>]*>\n?(.*?)\n?</pasted_content(?:\s[^>]*)?>\s*", S)
USER_QUERY_RE = re.compile(r"<user_query>\n?(.*?)\n?</user_query>", S)

INTERRUPT_RE = re.compile(r"^\s*\[Request interrupted by user[^\]]*\]\s*$")
PROBE_RE = re.compile(r"^\s*(?:[^\n]{0,80}[.:]\s+)?(Reply|Say|Respond)( with)? (exactly|only|OK)\b", re.I)
PERSONA_RE = re.compile(r"^\s*You are (a|an|the|assisting|now|shown|given|Codex|Claude)\b")
DISPATCH_RE = re.compile(r"^\s*(The )?[Uu]ser (is|has|wants|asked|says|said|would like)\b")
CHANNEL_RE = re.compile(r"^\s*\[channel=([\w-]+)(?:\s+kind=([\w-]+))?\]\s*")
MACHINE_CHANNELS = {"internal", "test", "blackbox", "verify"}
MACHINE_CHANNEL_KINDS = {"cron", "maintenance", "schedule", "scheduled", "heartbeat"}
USER_REQUEST_TAIL_RE = re.compile(r"User request:\s*\n?", S)
SENDER_TAG_RE = re.compile(r"^\s*\[(?:Fx|DDay|Darrell Day)\b[^\]\n]*\]\s*")
REPLYING_TO_RE = re.compile(r"^\s*\[Replying to: .*?\]\s*\n", S)
GROUP_CHAT_USER_LINE_RE = re.compile(r"^\s*You \(user\):\s*(.*)$", re.M)

# Text that another agent or the app wrote and that arrives in the user slot of a session a
# person opened. A Claude Code or Codex pane records text typed by another agent with the same
# "human" origin flag as text typed by a person, so the flag alone cannot be trusted.
AGENT_OPENER_RE = re.compile(
    r"^\s*(?:"
    r"\[(?:companion-audit|shepherd|sidecar|supervisor lane)[^\]]*\]"
    r"|Companion check:|ROLE:|AUDIT (?:RESULT|REQUEST)\b"
    r"|(?:Fable|Claude|Codex|Opus|Sonnet|Shepherd|Hermes|Sol|Terra|Luna|Astra)\s+(?:peer message|peer|head|w\w{1,3}:p\d+)\b"
    r"|Main (?:Codex|Claude|Antigravity|Gemini) clarification\b"
    r"|Read\s+/Users/[^/\s]+/[^\n]*brief\.md\s+in\s+full\b"
    r"|Shepherd\s+[—-]"
    r"|Another (?:Claude|Codex|agent) session sent a message"
    r"|This came from another (?:Claude|Codex) session"
    r"|Message Type:\s*(?:NEW_TASK|MESSAGE|FINAL_ANSWER)\b"
    r"|\[Message\]\s+timestamp="
    r"|You have just started\.\s*Your assignment"
    r"|Your assignment \(recorded on the board"
    r"|SubagentHandback\b"
    r"|Other agents active in this session,\s*addressable via SendMessage"
    r"|Full transcript available at:"
    r"|Read the output file to retrieve the result:"
    r"|You are summarizing a Claude Code session"
    r"|Analyze every compact session"
    r"|(?:/plan\s+)?(?:dgm\s+)?You were started by another agent"
    r"|The user just ended their realtime session"
    r"|\[SYSTEM DIRECTIVE:|<!--\s*OMO_INTERNAL_INITIATOR|\[(?:search|analyze|ultrawork|plan)-mode\]"
    r"|Analyze the attached file and extract the requested information"
    r"|<scheduled-task\b|\[System: "
    r")", re.I)
# Openers seen on long, formal work orders that a supervising agent types into a terminal pane.
# The app marks them as typed by a person, and nothing in the record says otherwise, so these
# go to `unsure`. Lesson 5 (labeling) is where this class gets a measured error rate.
ORCHESTRATION_RE = re.compile(r"^\s*(Resume this same|Make one (?:\w+ )?bounded|Continue Work Order \d|IMPLEMENT task\b"
                              r"|Evaluate which\b|Read HANDOFF\.md completely"
                              r"|#\s*WORK ORDER\b|NEW ORCHESTRATOR DIRECTIVE|⚠️\s*DMUX REFRESH|You are (?:the )?successor\b)")
ROLE_TAG_RE = re.compile(r"^\s*\[(?!Image #)[a-z][a-z0-9 —-]{2,48}\]\s")

# ---- tool results and other records that carry a person's decision ----
TOOL_RESULT_SIGNAL_SQL = (r"^\s*(The user doesn.t want to|User has answered your questions|Your questions have been answered"
                          r"|The user answered: |User has approved your plan|The user has (rejected|approved)"
                          r"|The user denied|User rejected|User declined|\{\"answers\")|\"ev\":\"answered\"")
TOOL_RESULT_SIGNAL_RE = re.compile(TOOL_RESULT_SIGNAL_SQL)
USER_SAID_RE = re.compile(r"the user said:\s*\n?(?P<said>.*)\Z", S | re.I)
CLARIFY_RE = re.compile(r"^\s*The user wants to clarify these questions", re.I)
ANSWERS_RE = re.compile(r"^\s*(?:User has answered your questions|Your questions have been answered|The user answered):\s*"
                        r"(?P<ans>.*?)(?:\.?\s*You can now continue.*)?\Z", S)
COMMAND_NAME_RE = re.compile(r"^\s*(?:<command-message>.*?</command-message>\s*)?<command-name>\s*(?P<name>.*?)\s*</command-name>", S)
COMMAND_ARGS_RE = re.compile(r"<command-args>\s*(?P<args>.*?)\s*</command-args>", S)
BASH_INPUT_RE = re.compile(r"^\s*<bash-input>(?P<cmd>.*?)</bash-input>", S)
COMPACTION_RE = re.compile(r"^\s*This session is being continued from a previous conversation")
APP_NOTE_RE = re.compile(r"^\s*(Stop hook feedback|Caveat: The messages below were generated by the user while running local commands"
                         r"|\[Image: (original|source)|Base directory for this skill)")

# Openers of records Claude Code inserts by itself. In a session log each carries the isMeta flag.
# The usage-dashboard database dropped that flag, so for its rows the text is the only evidence.
# Each opener below was seen on flagged records in real session logs.
DASHBOARD_APP_TEXT_RE = re.compile(
    r"^\s*(?:Continue from where you left off\.\s*$"
    r"|A session-scoped Stop hook is now active"
    r"|Goal check-in:"
    r"|The coordinator sent a message while you were working"
    r"|\[SYSTEM NOTIFICATION - NOT USER INPUT\]"
    r"|ultraplan: cannot launch"
    r"|#\s+/\w"                                    # the body of a slash command, expanded by the app
    r"|#\s+[^\n]{0,80}\b(?:Skill|Command)\s*\n"     # the body of a skill or command file
    r"|#\s+[^\n]{1,80}\n\s*You are (?:helping|a|an|the)\b"   # a skill body that opens with a title line
    r"|##\s+Context Usage\b"                       # output of the /context command
    r"|The user just ran /"                         # text the app writes for a built-in command
    r")")

# A fixed note some script puts ahead of each prompt it sends through `claude -p`.
HEADLESS_WRAPPER_RE = re.compile(r"^\s*IMPORTANT: You are running in non-interactive --print mode")

# ---- Codex ----
REALTIME_RE = re.compile(r"<realtime_delegation>", S)
REALTIME_INPUT_RE = re.compile(r"<input>\n?(.*?)\n?</input>", S)
QUESTION_REPLY_RE = re.compile(r"^\s*<send_user_message_question_reply>\s*(?P<ans>.*?)\s*</send_user_message_question_reply>", S)
TURN_ABORTED_RE = re.compile(r"^\s*<turn_aborted>", S)
BROWSER_COMMENTS_RE = re.compile(r"^\s*#\s*Browser comments:", S)
COMMENT_LINE_RE = re.compile(r"^Comment:[ \t]*\n?(?P<c>.*?)(?=\n\s*\n|\Z)", S | re.M)
MY_REQUEST_RE = re.compile(r"^(?P<pre>(?:\s*#\s*(Files mentioned by the user|Files pasted by the user|In app browser|Page context"
                           r"|Browser comments).*?)?^\s*##\s*My request(?: for Codex)?:\s*\n?)", S | re.M)
USER_SHELL_RE = re.compile(r"^\s*<user_shell_command>\s*(?:<command>)?(?P<cmd>.*?)(?:</command>|</user_shell_command>)", S)
CODEX_NOT_PERSON_HEADS = [
    ("codex.reviewerPrompt", re.compile(r"^\s*The following is the [\w .-]*agent history", re.I)),
    ("codex.internalContext", re.compile(r"^\s*<(codex_internal_context|goal_context|turn_context|permissions|external_codex_apps_open_page)\b")),
    ("codex.delegationFromAgent", re.compile(r"^\s*<(codex_delegation|subagent_notification)>")),
    ("codex.skillBody", re.compile(r"^\s*<skill>\s*<name>")),
    ("codex.automation", re.compile(r"^\s*(<heartbeat>|Automation:\s)")),
    ("codex.compactionSummary", re.compile(r"^\s*(This session is being continued from a previous conversation|You were previously working|Please continue from where|Another language model started to solve)")),
    ("codex.planRelay", re.compile(r"^\s*A previous agent produced the plan below", re.I)),
    ("codex.applyPatchWarning", re.compile(r"^\s*Warning: apply_patch was requested via exec_command\.")),
]
CODEX_PLAN_BUTTON_RE = re.compile(r"^\s*PLEASE IMPLEMENT THIS PLAN:")
CODEX_REVIEW_BUTTON_RE = re.compile(r"^\s*(Review the current code changes|<user_action>|<context>User initiated a review task"
                                    r"|## Code review guidelines:)", re.I)
CODEX_TEMPLATE_RE = re.compile(r"^\s*<(task|role)>")
CODEX_PERSON_ORIGINATORS = ("codex-tui", "codex desktop", "codex_work_desktop", "codex_cli_rs", "codex_vscode", "codex-cli")

HERMES_NOT_PERSON_CLIENTS = {"cron", "kanban", "tool", "subagent", "blackbox", "verification"}
HERMES_NOTICE_HEADS = [
    ("hermes.gatewayNotice", re.compile(r"^\s*\[IMPORTANT: ")),
    ("hermes.cronOutput", re.compile(r"^\s*\[Cronjob \"")),
    ("hermes.delegationReport", re.compile(r"^\s*\[ASYNC DELEGATION ")),
    ("hermes.systemNote", re.compile(r"^\s*\[System( note)?: ")),
    ("hermes.compactionNote", re.compile(r"^\s*\[(Your active task list was preserved|CONTEXT COMPACTION)")),
    ("hermes.iterationLimitNotice", re.compile(r"^\s*You've reached the maximum number of tool-calling iterations")),
    ("hermes.appContextNote", re.compile(r"^\s*\[(Slack app context|voice message could not be transcribed)")),
    ("hermes.agentMessage", re.compile(r"^\s*Message from ")),
]
FENCED_RE = re.compile(r"```\n?(.*?)\n?```", S)
HISTORY_PRODUCTS = ("claudeCodeHistory", "codexHistory", "opencodeHistory", "omnigentHistory")

# ---- Antigravity CLI/IDE and Teamup ----
ANTIGRAVITY_PRODUCTS = ("antigravity", "antigravityCli", "antigravityIde")
AG_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", S | re.I)
AG_SWARM_BOARD_RE = re.compile(
    r"\[swarm\]|\[board\]|new board message #|recorded on the board as #",
    re.I,
)
AG_SWARM_MARKER_RE = re.compile(
    r"<swarm_worker>|swarm_monitor|swarm_narrator|\bswarm_worker\b",
    re.I,
)
AG_SYSTEM_MESSAGE_RE = re.compile(r"<SYSTEM_MESSAGE>", re.I)
AG_TEAMMATE_RE = re.compile(r"<teammate-message\b", re.I)
AG_INTER_AGENT_MSG_RE = re.compile(
    r"\[Message\]\s+timestamp=[^\n]*?sender=([a-zA-Z0-9._:/-]+)",
    re.I,
)
AG_AGENT_BRIEF_RE = re.compile(
    r"^\s*(?:/plan\s+)?(?:dgm\s+)?(?:"
    r"You were started by another agent"
    r"|#\s*One-pass independent audit of a system design"
    r"|The owner of this project wants one open pass from a model built by a different lab"
    r")",
    re.I,
)
AG_SKILL_INJECTION_RE = re.compile(
    r"<SKILL>|The user has mentioned some items in the form @\[ITEM\]|is a \[Slash Command\]:",
    re.I,
)
AG_BARE_SLASH_RE = re.compile(r"^\s*/[a-zA-Z0-9._-]+(?:\s+dgm)?\s*$")


def first(d, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return None


def flags_of(row):
    f = row.get("source_flags")
    if not f:
        return {}
    try:
        return json.loads(f) if isinstance(f, str) else dict(f)
    except (ValueError, TypeError):
        return {}


def strip_spans(text, product):
    """Remove every matching span. Returns (remaining text, [{rule, start, end}])."""
    hits = []
    for rid, products, pat in SPAN_RULES:
        if products and product not in products:
            continue
        for m in pat.finditer(text):
            hits.append((m.start(), m.end(), rid))
    out, removed, cur = [], [], 0
    for start, end, rid in sorted(hits):
        if start < cur:
            continue
        out.append(text[cur:start]); removed.append({"rule": rid, "start": start, "end": end}); cur = end
    out.append(text[cur:])
    return "".join(out), removed


def relay_unwrap(res):
    """Strip a gateway's channel tag and context from res['text_typed']. Returns the channel or None."""
    ch = CHANNEL_RE.match(res["text_typed"])
    if not ch:
        return None
    res["removed"].append({"rule": "span.channelPrefix", "note": "leading [channel=...] tag"})
    res["text_typed"] = res["text_typed"][ch.end():]
    tail = USER_REQUEST_TAIL_RE.search(res["text_typed"])
    if tail:
        res["removed"].append({"rule": "span.relayContext", "note": "gateway text before 'User request:'"})
        res["text_typed"] = res["text_typed"][tail.end():]
    return ch


def answers_text(text):
    """Flatten a {"answers": {question: {"answers": [...]}}} tool result into 'question: answer' lines."""
    try:
        data = json.loads(text)
        parts = []
        for qid, val in (data.get("answers") or {}).items():
            ans = val.get("answers") if isinstance(val, dict) else val
            parts.append(f"{qid}: {'; '.join(map(str, ans)) if isinstance(ans, list) else ans}")
        return "\n".join(parts)
    except (ValueError, AttributeError, TypeError):
        return text


_ANSI_ESC_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


def wut_answers(text):
    out = []
    for raw_line in text.splitlines():
        line = _ANSI_ESC_RE.sub("", raw_line).strip()
        if not line.startswith("{") or '"ev"' not in line or '"answered"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(rec, dict)
            and rec.get("ev") == "answered"
            and isinstance(rec.get("answer"), dict)
            and isinstance(rec.get("interview"), str)
            and len(rec.get("interview")) >= 16
            and "<uuid>" not in rec.get("interview")
        ):
            out.append(json.dumps(rec["answer"], ensure_ascii=False))
    return "\n".join(out)


def decide(row):
    """row: product, client, role, kind, text, source_flags, is_subagent, attachments,
    plus two facts buildWarehouse.py works out from the session:
      session        the session's seq-0 facts (Codex originator, source, thread_source)
      later_in_chat  true for a user message that is not the first one in its session"""
    product, kind, role = row["product"], row["kind"], row.get("role")
    text = row.get("text") or ""
    f = flags_of(row)
    res = dict(author="darrell", signal="prompt", modality="text", via="direct", rule=None,
               text_typed=text, pasted=None, removed=[])

    def out(author, signal, rule, **kw):
        res.update(author=author, signal=signal, rule=rule, **kw)
        if res["author"] != "notDarrell" and res["signal"] in ("prompt", "queuedPrompt") and not (res["text_typed"] or "").strip():
            res["signal"] = "attachmentOnly" if (row.get("attachments") or res["pasted"]) else "blank"
        return res

    # ---------- records with no free text: decisions ----------
    if kind == "feedback":
        return out("darrell", "feedback", "row.feedback")
    if f.get("subtype") == "permission_response":
        return out("darrell", "permissionDecision", "cowork.permissionResponse",
                   text_typed=f"{f.get('tool_name')}: {f.get('decision')}, granted={f.get('granted')}")
    if first(f, "payload", "payload_type") == "thread_rolled_back":
        return out("darrell", "undo", "codex.threadRolledBack", text_typed="")
    if kind == "interrupt" or INTERRUPT_RE.match(text):
        if row.get("is_subagent"):
            return out("notDarrell", "none", "row.subagentSession")
        return out("darrell", "interrupt", "row.interrupt", text_typed="")

    # ---------- tool results that record a person's answer or refusal ----------
    if kind == "tool_result":
        if not TOOL_RESULT_SIGNAL_RE.search(text):
            return out("notDarrell", "none", "row.toolResult")
        if text.lstrip().startswith('{"answers"'):
            return out("darrell", "dialogAnswer", "row.answersInToolResult", text_typed=answers_text(text))
        if '"ev":"answered"' in text or '"ev": "answered"' in text:
            wut_ans = wut_answers(text)
            if wut_ans:
                return out("darrell", "dialogAnswer", "row.interviewAnswers", text_typed=wut_ans)
            return out("notDarrell", "none", "row.toolResult")
        m = ANSWERS_RE.search(text)
        if m:
            return out("darrell", "dialogAnswer", "row.answeredQuestionDialog", text_typed=m.group("ans"))
        m = USER_SAID_RE.search(text)
        if m and CLARIFY_RE.match(m.group("said")):
            return out("darrell", "dialogAnswer", "row.dismissedQuestionDialog", text_typed="")
        if m and m.group("said").strip():
            return out("darrell", "toolRejection", "row.rejectedToolWithReason", text_typed=m.group("said"))
        if re.match(r"^\s*(User has approved|The user has approved)", text):
            return out("darrell", "dialogAnswer", "row.approvedPlan", text_typed="")
        return out("darrell", "toolRejection", "row.rejectedTool", text_typed="")

    if product in HISTORY_PRODUCTS or f.get("store") in ("aiService.prompts", "aiService.generations") \
            or f.get("file") == "prompt_history.jsonl":
        return out("darrell", "promptHistory", "row.typedPromptLog")
    if product == "codexDictation":
        return out("darrell", "promptHistory", "codex.dictationLog", modality="dictation")
    if product == "augustDb":
        cls = f.get("augustAuthorClass")
        return out("unsure" if cls == "supervisor_lane" else "darrell", "promptOnlyInAugustDb", "augustDb.recoveredPrompt",
                   via="relay" if cls == "human_via_relay" else "direct")
    if product == "instructionFile":
        return out("darrell", "standingInstruction", "instructionFile.handWritten")

    # ---------- ChatGPT ----------
    if product == "chatgpt":
        if kind == "context_injection" or f.get("is_user_system_message"):
            fenced = FENCED_RE.findall(text)
            if fenced:
                res["removed"].append({"rule": "span.customInstructionWrapper", "note": "kept only the text inside the ``` fences"})
            return out("darrell", "standingInstruction", "chatgpt.customInstructions",
                       text_typed="\n\n".join(x for x in fenced if x.strip()) if fenced else text)
        if f.get("voice_mode_message") or f.get("bidi_voice_mode_message"):
            res["modality"] = "voice"
        elif f.get("dictation"):
            res["modality"] = "dictation"
        if f.get("is_visually_hidden_from_conversation"):
            return out("unsure", "prompt", "chatgpt.hiddenFromConversation")
        return out("darrell", "prompt", "chatgpt.userMessage")

    # ---------- claude.ai chats and design chats ----------
    if product in ("claudeAi", "claudeDesign"):
        if kind == "context_injection":
            if f.get("projectPrompt"):
                return out("darrell", "standingInstruction", "claudeAi.projectInstructions")
            if f.get("projectDoc"):
                return out("unsure", "chosenDocument", "claudeAi.projectDocument")
            return out("notDarrell", "none", "claudeAi.appInjection")
        return out("darrell", "prompt", "claudeAi.userMessage")

    # ---------- every other product: remove inserted blocks, set pasted text aside ----------
    typed, removed = strip_spans(text, product)
    pasted = PASTED_RE.findall(typed)
    if pasted:
        typed = PASTED_RE.sub("", typed)
        removed.append({"rule": "span.pastedContent", "note": f"{len(pasted)} pasted block(s) moved to the pasted column"})
        res["pasted"] = "\n-----\n".join(pasted)
    res.update(text_typed=typed, removed=removed)
    origin = f.get("origin")
    if origin is None and isinstance(f.get("attachment"), dict):
        origin = f["attachment"].get("origin")
    origin_kind = (origin.get("kind") if isinstance(origin, dict) else origin) or f.get("originKind")
    signal = "queuedPrompt" if (f.get("type") == "queue-operation" or (f.get("attachment") or {}).get("type") == "queued_command") else "prompt"

    # ---------- Antigravity CLI and Antigravity IDE ----------
    if product in ANTIGRAVITY_PRODUCTS:
        turn_origin = str(f.get("turnOrigin") or "").strip()
        req_m = AG_USER_REQUEST_RE.search(text)
        ag_req = req_m.group(1).strip() if req_m else typed.strip()
        has_skill_payload = bool(AG_SKILL_INJECTION_RE.search(text))
        is_bare_slash = bool(AG_BARE_SLASH_RE.match(ag_req))

        is_swarm_worker = (
            turn_origin == "swarm_worker"
            or bool(f.get("isSwarmWorker"))
            or (
                bool(row.get("is_subagent"))
                and (bool(f.get("member_name")) or bool(AG_SWARM_MARKER_RE.search(text)))
            )
        )
        if is_swarm_worker:
            return out("notDarrell", "none", "ag.swarmWorkerSession", via="swarm")
        if row.get("is_subagent"):
            return out("notDarrell", "none", "row.subagentSession", via="subagent")
        if turn_origin == "swarm_board" or AG_SWARM_BOARD_RE.search(text) or AG_SWARM_MARKER_RE.search(text):
            return out("notDarrell", "none", "ag.swarmBoardNotice", via="swarm")
        msg_m = AG_INTER_AGENT_MSG_RE.search(text)
        if (
            turn_origin == "subagent"
            or AG_TEAMMATE_RE.search(text)
            or (msg_m and msg_m.group(1).strip().split("/", 1)[0].lower() != "system")
        ):
            return out("notDarrell", "none", "ag.subagentMessage", via="subagent")
        if turn_origin == "agent_brief" or AG_AGENT_BRIEF_RE.match(ag_req) or AGENT_OPENER_RE.match(ag_req):
            return out("notDarrell", "none", "teamup.agentBrief", via="subagent")
        if (
            turn_origin == "skill_injection"
            or (has_skill_payload and (is_bare_slash or not ag_req or bool(AG_SKILL_INJECTION_RE.search(ag_req))))
        ):
            return out("notDarrell", "none", "ag.systemNotice")
        if (
            turn_origin == "system_message"
            or role == "system"
            or kind in ("context_injection", "compaction_summary", "system_prompt", "meta")
            or AG_SYSTEM_MESSAGE_RE.search(text)
        ):
            return out("notDarrell", "none", "ag.systemNotice")

        if req_m:
            res["removed"].append({"rule": "span.outsideUserRequest", "note": "kept only the <USER_REQUEST> contents"})
            cleaned_req, extra_rem = strip_spans(ag_req, product)
            res["removed"].extend(extra_rem)
            res["text_typed"] = typed = cleaned_req.strip()
        if not typed.strip() and (removed or res["removed"]) and not res["pasted"]:
            return out("notDarrell", "none", "row.onlyInsertedBlocks")
        if PROBE_RE.match(typed):
            return out("unsure", "prompt", "row.exactReplyProbe")
        return out("darrell", signal, "ag.userMessage")

    # ---------- Teamup cross-lab runs and boards ----------
    if product == "teamup":
        turn_origin = str(f.get("turnOrigin") or "").strip()
        if turn_origin == "swarm_board" or AG_SWARM_BOARD_RE.search(text):
            return out("notDarrell", "none", "ag.swarmBoardNotice", via="swarm")
        if turn_origin == "human" and not row.get("is_subagent"):
            return out("darrell", signal, "teamup.humanBoardMessage")
        return out("notDarrell", "none", "teamup.agentBrief", via="subagent")

    if kind == "context_injection" and signal != "queuedPrompt":
        if product in ("claudeCode", "cowork", "claudeCodeCloud"):
            return out("notDarrell", "none", "claude.appInsertedRecord")
        if product == "codexExtras":
            return out("darrell", "standingInstruction", "codex.goalOrStandingText")
        return out("notDarrell", "none", "row.appInjectedContext")

    # Text another agent or the app wrote, whatever origin flag the app recorded.
    if AGENT_OPENER_RE.match(typed) or (removed and any(r["rule"] in ("span.agentMessage", "span.taskNotification") for r in removed)
                                        and AGENT_OPENER_RE.match(typed or "Another Claude session sent a message")):
        return out("notDarrell", "none", "row.agentAuthoredOpener")
    if any(r["rule"] in ("span.agentMessage", "span.taskNotification") for r in removed) and (
        origin_kind != "human" or not typed.strip()
    ):
        return out("notDarrell", "none", "row.deliveredAgentOrTaskMessage")

    # ---------- Hermes and OpenClaw gateways ----------
    if product in ("hermes", "openclaw"):
        client = row.get("client") or ""
        if row.get("is_subagent") or client in HERMES_NOT_PERSON_CLIENTS:
            return out("notDarrell", "none", "hermes.timerOrAgentSession")
        if client == "ocuclaw":
            if typed.startswith("A new session was started"):
                return out("notDarrell", "none", "openclaw.sessionStartNotice")
            return out("darrell", "prompt", "openclaw.spokenMessage", modality="voice")
        ch = relay_unwrap(res)
        if ch:
            if ch.group(1).lower() in MACHINE_CHANNELS or (ch.group(2) or "").lower() in MACHINE_CHANNEL_KINDS:
                return out("notDarrell", "none", "hermes.internalChannel")
            if PROBE_RE.match(res["text_typed"]):
                return out("unsure", "prompt", "row.exactReplyProbe")
            if not res["text_typed"].strip():
                return out("notDarrell", "none", "row.onlyInsertedBlocks")
            return out("darrell", "prompt", "hermes.relayedMessage", via="relay",
                       modality="voice" if ch.group(1).lower() == "voice" else "text")
        for rid, pat in HERMES_NOTICE_HEADS:
            if pat.match(typed):
                return out("notDarrell", "none", rid)
        if typed.lstrip().startswith("[Group chat:"):
            mine = [m.strip() for m in GROUP_CHAT_USER_LINE_RE.findall(typed) if m.strip()]
            if mine:
                res["removed"].append({"rule": "span.groupChatWrapper", "note": "kept only the 'You (user):' lines"})
                return out("darrell", "prompt", "hermes.groupChatUserLines", text_typed="\n".join(mine))
            return out("notDarrell", "none", "hermes.agentGroupChat")
        if PROBE_RE.match(typed):
            return out("unsure", "prompt", "row.exactReplyProbe")
        if typed.lstrip().startswith("[Recent channel messages"):
            return out("unsure", "prompt", "hermes.recentChannelWrapper")
        if PERSONA_RE.match(typed):
            return out("unsure", "prompt", "row.personaPrompt")
        if not typed.strip() and removed:
            return out("notDarrell", "none", "row.onlyInsertedBlocks")
        via = "relay" if client in ("discord", "slack", "telegram") else "direct"
        for pat, rid in ((SENDER_TAG_RE, "span.senderTag"), (REPLYING_TO_RE, "span.replyQuote")):
            m = pat.match(res["text_typed"])
            if m:
                res["removed"].append({"rule": rid, "note": "leading gateway tag"})
                res["text_typed"] = res["text_typed"][m.end():]
        return out("darrell", "prompt", "hermes.userMessage", via=via)

    # ---------- Claude Code, Cowork, Claude Code cloud ----------
    if product in ("claudeCode", "cowork", "claudeCodeCloud"):
        if row.get("is_subagent"):
            return out("notDarrell", "none", "row.subagentSession")
        if f.get("isCompactSummary") or COMPACTION_RE.match(text):
            return out("notDarrell", "none", "claude.compactionSummary")
        if origin_kind in ("task-notification", "peer"):
            return out("notDarrell", "none", "claude.originNotHuman")
        m = COMMAND_NAME_RE.match(text)
        if m:
            args = COMMAND_ARGS_RE.search(text)
            return out("darrell", "command", "claude.slashCommand",
                       text_typed=(m.group("name") + " " + (args.group("args") if args else "")).strip())
        m = BASH_INPUT_RE.match(text)
        if m:
            return out("darrell", "command", "claude.shellCommand", text_typed="!" + m.group("cmd").strip())
        if signal == "queuedPrompt" and typed.lstrip().startswith("/"):
            return out("darrell", "command", "claude.slashCommand")
        if f.get("isMeta") or APP_NOTE_RE.match(typed):
            return out("notDarrell", "none", "claude.appInsertedRecord")
        ch = relay_unwrap(res)
        if ch:
            if ch.group(1).lower() in MACHINE_CHANNELS or (ch.group(2) or "").lower() in MACHINE_CHANNEL_KINDS:
                return out("notDarrell", "none", "hermes.internalChannel")
            if PROBE_RE.match(res["text_typed"]):
                return out("unsure", "prompt", "row.exactReplyProbe")
            if res["text_typed"].strip():
                return out("darrell", signal, "hermes.relayedMessage", via="relay")
            return out("notDarrell", "none", "row.onlyInsertedBlocks")
        if not typed.strip() and removed and not res["pasted"]:
            return out("notDarrell", "none", "row.onlyInsertedBlocks")
        if PROBE_RE.match(typed):
            return out("unsure", "prompt", "row.exactReplyProbe")
        if ROLE_TAG_RE.match(typed):
            return out("notDarrell", "none", "row.agentRoleTag")
        if product == "cowork" and DISPATCH_RE.match(typed):
            return out("unsure", signal, "cowork.dispatchRelay")
        if PERSONA_RE.match(typed) and origin_kind != "human":
            return out("unsure", signal, "row.personaPrompt")
        if ORCHESTRATION_RE.match(typed):
            return out("unsure", signal, "row.workOrderStylePrompt")
        if str(f.get("entrypoint") or "").startswith("sdk-") and origin_kind != "human":
            return out("unsure", signal, "claude.headlessSession")
        return out("darrell", signal, "claude.userMessage")

    # ---------- Codex ----------
    if product == "codex":
        meta = row.get("session") or {}
        originator = str(first(f, "originator") or first(meta, "originator") or "").lower()
        source = first(f, "source", "session_source") or first(meta, "source", "session_source")
        source = str(source.get("type") if isinstance(source, dict) and source.get("type") else source or "").lower()
        thread_source = str(first(f, "thread_source") or first(meta, "thread_source") or "").lower()
        # The desktop app records its own id on text typed into it (typed_twin: the model-facing
        # copy of such a message, found by buildWarehouse.py).
        typed_into_app = bool(f.get("client_id")) or bool(row.get("typed_twin"))
        if TURN_ABORTED_RE.match(text):
            if row.get("is_subagent"):
                return out("notDarrell", "none", "row.subagentSession")
            return out("darrell", "interrupt", "codex.turnAborted", text_typed="")
        if row.get("is_subagent") and not typed_into_app and not f.get("replayed"):
            return out("notDarrell", "none", "row.subagentSession")       # the parent agent's task for its child
        if thread_source == "automation":
            return out("notDarrell", "none", "codex.automationSession")
        for rid, pat in CODEX_NOT_PERSON_HEADS:
            if pat.match(typed):
                return out("notDarrell", "none", rid)
        if first(f, "record", "record_type") == "realtime_item":
            return out("darrell", "prompt", "codex.realtimeTranscript", modality="voice")
        if thread_source in ("voice_chat", "realtime_voice"):
            res["modality"] = "voice"
        if REALTIME_RE.search(text):
            spoken = REALTIME_INPUT_RE.findall(text)
            if not spoken or not "".join(spoken).strip():
                return out("notDarrell", "none", "row.onlyInsertedBlocks")
            res["removed"].append({"rule": "span.outsideRealtimeInput", "note": "kept only the <input> contents"})
            return out("darrell", "prompt", "codex.realtimeVoice", modality="voice", text_typed="\n".join(spoken))
        m = QUESTION_REPLY_RE.match(text)
        if m:
            return out("darrell", "dialogAnswer", "codex.questionReply", text_typed=m.group("ans"))
        m = USER_SHELL_RE.match(text)
        if m:
            return out("darrell", "command", "codex.shellCommand", text_typed="!" + m.group("cmd").strip())
        m = COMMAND_NAME_RE.match(text)
        if m:
            args = COMMAND_ARGS_RE.search(text)
            return out("darrell", "command", "claude.slashCommand",
                       text_typed=(m.group("name") + " " + (args.group("args") if args else "")).strip())
        if CODEX_PLAN_BUTTON_RE.match(typed):
            return out("darrell", "dialogAnswer", "codex.implementPlanButton", text_typed="")
        if CODEX_REVIEW_BUTTON_RE.match(typed):
            return out("darrell", "command", "codex.reviewButton", text_typed="")
        ch = relay_unwrap(res)                      # a chat gateway passed the message into Codex
        if ch:
            if ch.group(1).lower() in MACHINE_CHANNELS or (ch.group(2) or "").lower() in MACHINE_CHANNEL_KINDS:
                return out("notDarrell", "none", "hermes.internalChannel")
            if PROBE_RE.match(res["text_typed"]):
                return out("unsure", "prompt", "row.exactReplyProbe")
            if not res["text_typed"].strip():
                return out("notDarrell", "none", "row.onlyInsertedBlocks")
            return out("darrell", "prompt", "hermes.relayedMessage", via="relay",
                       modality="voice" if ch.group(1).lower() == "voice" else res["modality"])
        if BROWSER_COMMENTS_RE.match(typed):       # keep the comment he typed on the page, and his request
            comments = [c.strip() for c in COMMENT_LINE_RE.findall(typed) if c.strip()]
            tail = MY_REQUEST_RE.match(typed)
            request = typed[tail.end():].strip() if tail else ""
            res["removed"].append({"rule": "span.browserCommentWrapper", "note": "kept the Comment lines and the request"})
            res["text_typed"] = typed = "\n".join(comments + ([request] if request else []))
        else:
            m = MY_REQUEST_RE.match(typed)
            if m:
                res["removed"].append({"rule": "span.filesPreamble", "note": "preamble before '## My request'"})
                res["text_typed"] = typed = typed[m.end():]
        if not typed.strip() and (removed or res["removed"]) and not res["pasted"]:
            return out("notDarrell", "none", "row.onlyInsertedBlocks")
        if PROBE_RE.match(typed):
            return out("unsure", "prompt", "row.exactReplyProbe")
        if ROLE_TAG_RE.match(typed):
            return out("notDarrell", "none", "row.agentRoleTag")
        if PERSONA_RE.match(typed):
            return out("unsure", "prompt", "row.personaPrompt")
        if ORCHESTRATION_RE.match(typed):
            return out("unsure", "prompt", "row.workOrderStylePrompt")
        if "exec" in originator or source in ("exec", "mcp", "api", "sdk", "ci", "cloud"):
            return out("unsure", "prompt", "codex.execSession")
        if originator and not originator.startswith(CODEX_PERSON_ORIGINATORS):
            return out("unsure", "prompt", "codex.startedByOtherProgram")
        if CODEX_TEMPLATE_RE.match(typed):
            return out("unsure", "prompt", "codex.templatedPrompt")
        return out("darrell", "prompt", "codex.userMessage")

    # ---------- Cursor, Grok CLI, Gemini CLI ----------
    if product in ("cursor", "grokCli", "geminiCli"):
        if f.get("synthetic_reason") or f.get("isSimulatedMsg"):
            return out("notDarrell", "none", "editor.syntheticMessage")
        if re.match(r"^\s*\[Previous conversation summary", typed):
            return out("notDarrell", "none", "editor.conversationSummary")
        if f.get("isPlanExecution"):
            return out("darrell", "dialogAnswer", "cursor.planButton", text_typed="")
        queries = USER_QUERY_RE.findall(typed)
        if queries:        # the editor wraps the typed words in <user_query>; everything outside is context
            res["removed"].append({"rule": "span.outsideUserQuery", "note": "kept only the <user_query> contents"})
            res["text_typed"] = typed = "\n".join(queries)
        if row.get("is_subagent"):
            if row.get("later_in_chat"):
                return out("unsure", "prompt", "cursor.laterMessageInSubagentChat")
            return out("notDarrell", "none", "row.subagentSession")

    if row.get("is_subagent"):
        return out("notDarrell", "none", "row.subagentSession")
    if product in ("tokenDashboard", "gymLedger"):
        # Two stores that kept Claude Code text after the session logs were deleted: a usage
        # dashboard (user records and their entrypoint) and the July 2026 corpus database (user and
        # model text). Neither kept the flags Claude Code uses to mark records it inserted.
        src = "dashboard" if product == "tokenDashboard" else "julyDb"
        entry = str(f.get("entrypoint") or (row.get("session") or {}).get("entrypoint") or "")
        if COMPACTION_RE.match(text):
            return out("notDarrell", "none", "claude.compactionSummary")
        m = COMMAND_NAME_RE.match(text)
        if m:
            args = COMMAND_ARGS_RE.search(text)
            return out("darrell", "command", "claude.slashCommand",
                       text_typed=(m.group("name") + " " + (args.group("args") if args else "")).strip())
        m = BASH_INPUT_RE.match(text)
        if m:
            return out("darrell", "command", "claude.shellCommand", text_typed="!" + m.group("cmd").strip())
        if f.get("harness_injected") or f.get("synthetic"):
            return out("notDarrell", "none", "julyDb.markedInjected")
        if APP_NOTE_RE.match(typed) or DASHBOARD_APP_TEXT_RE.match(typed):
            return out("notDarrell", "none", src + ".appInsertedText")
        if not typed.strip() and removed and not res["pasted"]:
            return out("notDarrell", "none", "row.onlyInsertedBlocks")
        if PROBE_RE.match(typed):
            return out("unsure", "prompt", "row.exactReplyProbe")
        if ROLE_TAG_RE.match(typed):
            return out("notDarrell", "none", "row.agentRoleTag")
        if entry.startswith("sdk-") or HEADLESS_WRAPPER_RE.match(typed):
            return out("unsure", "prompt", "claude.headlessSession")
        if PERSONA_RE.match(typed):
            return out("unsure", "prompt", "row.personaPrompt")
        if ORCHESTRATION_RE.match(typed):
            return out("unsure", "prompt", "row.workOrderStylePrompt")
        return out("darrell", "prompt", src + ".userMessage")
    if product == "dsh":
        if ((f.get("source") or {}).get("kind") if isinstance(f.get("source"), dict) else None) != "user":
            return out("notDarrell", "none", "row.appInjectedContext")
        return out("darrell", "prompt", "dsh.userMessage")
    if product == "savedTranscript":
        if not typed.strip():
            return out("unsure", "blank", "row.emptyText")
        return out("darrell", "prompt", "savedTranscript.speakerTurn")
    if product == "codexExtras":
        return out("darrell", "unsentDraft" if f.get("store") in ("drafts", "draft") else "prompt", "codex.extrasText")
    if product == "skydive":
        rec_kind = f.get("skydive_record")
        src_kind = f.get("source")
        if rec_kind == "task" and src_kind == "spoken_summary":
            return out("notDarrell", "none", "skydive.spokenSummary", modality="voice")
        if rec_kind == "task" and src_kind == "typed":
            return out("darrell", "prompt", "skydive.typedTask")
        if rec_kind == "history_item" and f.get("skydive_kind") == "user_text":
            return out("darrell", "prompt", "skydive.userText")
        return out("notDarrell", "none", "skydive.systemRecord")
    if product == "skysight":
        return out("notDarrell", "none", "skysight.desktopObservation")
    if not typed.strip() and removed and not res["pasted"]:
        return out("notDarrell", "none", "row.onlyInsertedBlocks")
    if PROBE_RE.match(typed):
        return out("unsure", "prompt", "row.exactReplyProbe")
    return out("darrell", "prompt", "row.userMessage")


# Plain description of every rule id, used by build/writeRulesReport.py.
RULES = {
    "row.subagentSession": "Another agent drives the session, and this message is the task that agent wrote for it.",
    "row.toolResult": "The product labels this event as user-side, but it holds the output of a tool.",
    "row.answeredQuestionDialog": "A tool result that records Darrell's answer to a multiple-choice question dialog.",
    "row.answersInToolResult": "A Codex or Cursor tool result that holds the answers Darrell picked or typed in a question dialog.",
    "row.interviewAnswers": "Answers Darrell gave in the Wut interview app, recorded inside a tool result.",
    "row.dismissedQuestionDialog": "Darrell closed a question dialog without answering. The text is the app's fixed sentence.",
    "row.rejectedToolWithReason": "A tool result that records Darrell refusing a tool call and typing a reason.",
    "row.rejectedTool": "A tool result that records Darrell refusing a tool call with no typed reason.",
    "row.approvedPlan": "A tool result that records Darrell approving a plan.",
    "row.feedback": "A thumbs-up or thumbs-down Darrell gave to an answer.",
    "row.interrupt": "Darrell pressed stop while the model was working. The product stores a fixed marker.",
    "row.typedPromptLog": "A line from a terminal's prompt history file. Counted only when no session log holds the same prompt.",
    "row.onlyInsertedBlocks": "After removing machine-inserted blocks, nothing is left.",
    "row.emptyText": "The event has no text and no inserted block.",
    "row.exactReplyProbe": "A short 'Reply with exactly: X' message. Health-check scripts send these, and a person can type them too.",
    "row.personaPrompt": "A prompt that opens with 'You are a ...'. Either Darrell pasted a role prompt or another program sent it.",
    "row.agentAuthoredOpener": "The text opens with a marker another agent or the app writes (for example '[companion-audit]', 'Fable peer message:', 'AUDIT RESULT', 'Another Claude session sent a message').",
    "row.deliveredAgentOrTaskMessage": "The record carried a message from another agent or a background-task notice, and the app did not mark it as typed by a person.",
    "row.agentRoleTag": "The message opens with a lower-case role tag in brackets, such as [shepherd follow-up]. Agents in a multi-agent setup sign messages this way.",
    "row.sameOpeningInManySessions": "The same opening text started 5 to 19 sessions of an agent tool on one day. A person can paste a kickoff prompt that often; a script can too.",
    "row.fanOutBatch": "The same opening text started 20 or more sessions of an agent tool on one day. A script or an agent fan-out sent it.",
    "row.appInjectedContext": "Context a tool placed in the user slot by itself (workspace instructions, skill lists, runtime notes, subagent reports).",
    "row.workOrderStylePrompt": "A long, formal work order with an opener such as 'Resume this same ...' or 'Continue Work Order 3'. A supervising agent types these into a terminal pane, and the app records them as typed by a person.",
    "dashboard.userMessage": "A Claude Code prompt kept by the usage-dashboard database, from a session whose log is gone. No rule objected. The database kept no flag for inserted records, so this class is less certain than claude.userMessage.",
    "dashboard.appInsertedText": "A dashboard row whose opening matches text Claude Code inserts by itself (skill and command bodies, image size notes, hook feedback, 'Continue from where you left off.').",
    "dashboard.sameOpeningInSeveralSessions": "A dashboard row whose first 80 characters (40 or more) open rows in 3 or more sessions. Expanded command bodies and scripted prompts repeat this way; a pasted template does too.",
    "julyDb.userMessage": "A Claude Code prompt kept by the July 2026 corpus database, from a session whose log is gone. No rule objected. That database kept the model's replies, so these rows have context. It kept no Claude Code record flags, so this class is less certain than claude.userMessage.",
    "julyDb.markedInjected": "The July database's importer marked the record as inserted by the app or as synthetic. That importer's rules were never reviewed, so this verdict leans on them.",
    "julyDb.appInsertedText": "A July-database row whose opening matches text Claude Code inserts by itself.",
    "julyDb.sameOpeningInSeveralSessions": "A July-database row whose first 80 characters (40 or more) open rows in 3 or more sessions.",
    "dsh.userMessage": "A DSH message whose source the harness marks as the user.",
    "row.userMessage": "No rule objected: treated as a message Darrell typed.",
    "chatgpt.userMessage": "A ChatGPT message with author role 'user' that was visible in the conversation.",
    "chatgpt.customInstructions": "ChatGPT custom instructions: text Darrell wrote in settings. ChatGPT wraps it in fixed sentences, which are removed.",
    "chatgpt.hiddenFromConversation": "A user-role ChatGPT message marked hidden from the conversation view. One of the four is a recording transcript.",
    "claudeAi.userMessage": "A claude.ai message whose sender is 'human'.",
    "claudeAi.projectInstructions": "The instruction text Darrell wrote for a claude.ai project.",
    "claudeAi.projectDocument": "A file Darrell uploaded to a claude.ai project. He chose it; who wrote it is unknown.",
    "claudeAi.appInjection": "A block claude.ai inserted into the user side (memory header, date note, tool listings).",
    "claude.userMessage": "A Claude Code user record with typed text and no sign of machine origin.",
    "claude.compactionSummary": "The summary Claude Code writes when a long session continues in a fresh context.",
    "claude.originNotHuman": "Claude Code's origin flag says the record came from a background task or another session.",
    "claude.slashCommand": "Darrell ran a slash command. The typed text is rebuilt as '/name arguments'.",
    "claude.shellCommand": "Darrell ran a shell command from the prompt box with '!'.",
    "claude.appInsertedRecord": "A record the app marks as inserted by itself (skill text, image size notes, hook feedback).",
    "claude.headlessSession": "The session ran through 'claude -p' or the SDK with no human-origin flag. A script or another agent probably sent the prompt.",
    "cowork.permissionResponse": "Darrell's answer to a permission prompt in Cowork (allow once, always, or deny).",
    "codex.userMessage": "A Codex user message in a session a person opened, with injected blocks removed.",
    "codex.turnAborted": "Darrell stopped Codex mid-turn. Codex stores a fixed <turn_aborted> marker.",
    "codex.threadRolledBack": "Darrell undid one or more turns in the Codex app.",
    "codex.automationSession": "The Codex thread was started by a scheduled automation.",
    "codex.reviewerPrompt": "A prompt Codex writes for its own approval reviewer.",
    "codex.internalContext": "An internal context block Codex places in the user slot.",
    "codex.delegationFromAgent": "A task handed over by another Codex thread, or a notice from a subagent.",
    "codex.skillBody": "The text of a skill file, inserted when a skill is used.",
    "codex.automation": "A heartbeat or 'Automation:' prompt from a timer.",
    "codex.compactionSummary": "The summary Codex writes when it shortens a long thread.",
    "codex.planRelay": "A plan passed along from an earlier agent.",
    "codex.applyPatchWarning": "A fixed warning from the tool runner.",
    "codex.realtimeVoice": "Speech from Codex's realtime voice mode. Only the transcribed <input> text is kept as Darrell's words.",
    "codex.realtimeTranscript": "A segment of Darrell's speech from Codex's realtime voice mode, stored in the desktop app's thread database.",
    "codex.questionReply": "Darrell's answer to a question Codex asked through its question dialog.",
    "codex.shellCommand": "A shell command Darrell ran from the Codex prompt box.",
    "codex.implementPlanButton": "Darrell pressed the button that tells Codex to carry out a plan. The text is a fixed template.",
    "codex.reviewButton": "Darrell pressed a review button. The text is a fixed template.",
    "codex.execSession": "The session was started with 'codex exec' or another entry with no chat window. Darrell may have typed the prompt in a shell, or a script or another agent may have sent it.",
    "codex.startedByOtherProgram": "Another program (for example Claude Code) started this Codex session, so its prompts are probably that program's.",
    "codex.templatedPrompt": "A prompt that opens with a <task> or <role> block.",
    "codex.dictationLog": "A line from Codex's log of dictated speech. Counted only when no session holds the same words.",
    "codex.goalOrStandingText": "A goal or other standing text Darrell set in the Codex app.",
    "codex.extrasText": "Text Darrell typed that sits in a Codex side store (an unsent draft, for example).",
    "cowork.dispatchRelay": "A Cowork message that describes the user in the third person ('User is away and wants ...'). A dispatching agent wrote it to pass on what Darrell asked for from another device.",
    "hermes.recentChannelWrapper": "A gateway wrapper that quotes recent channel messages, some of them Darrell's, before the new one.",
    "cursor.planButton": "Darrell pressed Cursor's button to carry out a plan. The text is a fixed template.",
    "cursor.laterMessageInSubagentChat": "A later message inside a Cursor subagent chat. The first message is the parent agent's task; later ones may be Darrell typing into that chat.",
    "hermes.timerOrAgentSession": "The Hermes session was started by a timer, a task board, a tool, or another agent.",
    "hermes.internalChannel": "The message arrived on a gateway channel no person types into (internal, test, maintenance).",
    "hermes.relayedMessage": "A message Darrell sent through a chat channel. The gateway's channel tag and context text are removed.",
    "hermes.userMessage": "A plain message in a Hermes session opened from the desktop app, terminal, or a chat channel.",
    "hermes.groupChatUserLines": "A group chat between agents and Darrell. Only the lines the gateway marks 'You (user):' are kept.",
    "hermes.agentGroupChat": "A group-chat turn that holds no line from Darrell.",
    "hermes.agentMessage": "A message from another agent, delivered into the session.",
    "hermes.gatewayNotice": "A bracketed [IMPORTANT: ...] notice the gateway writes.",
    "hermes.cronOutput": "The output of a scheduled job, delivered into the conversation.",
    "hermes.delegationReport": "A report that delegated background work finished.",
    "hermes.systemNote": "A bracketed [System: ...] note (model changed, previous turn interrupted).",
    "hermes.compactionNote": "A note the gateway writes when it shortens a long conversation.",
    "hermes.iterationLimitNotice": "A fixed notice that the tool-call limit was reached.",
    "hermes.appContextNote": "A note about app state (Slack view, a voice message that failed to transcribe).",
    "openclaw.spokenMessage": "Speech captured by the OpenClaw voice client and transcribed.",
    "openclaw.sessionStartNotice": "A fixed notice that a new voice session began.",
    "skydive.spokenSummary": "A task summary generated by Skydive from spoken voice input (not verbatim typed words).",
    "skydive.typedTask": "A task request typed directly into Skydive.",
    "skydive.userText": "A plaintext user_text history record stored by Skydive.",
    "skydive.systemRecord": "A sealed or metadata record stored by Skydive.",
    "skysight.desktopObservation": "A desktop observation event captured by Skysight on this Mac.",
    "editor.syntheticMessage": "A user-side message the tool marks as generated by itself.",
    "editor.conversationSummary": "A summary of the earlier conversation that the editor inserts when the chat gets long.",
    "savedTranscript.speakerTurn": "A user turn from a transcript saved by hand or by an export skill. The saving tool may have reworded it.",
    "instructionFile.handWritten": "An instruction file from agentOS/master or agentOS/humanWritten, stored whole.",
    "augustDb.recoveredPrompt": "A prompt whose raw session log no longer exists. Its text comes from the August 2026 database, already cleaned by the August rules.",
    "span.systemReminder": "A <system-reminder> block the app inserts beside a typed message.",
    "span.taskNotification": "A <task-notification> block reporting that a background job finished.",
    "span.agentMessage": "A message from another agent session, delivered inside the user slot.",
    "span.localCommandOutput": "Printed output of a local command, inserted by the app.",
    "span.localCommandCaveat": "The app's caveat note before local command output.",
    "span.shellEcho": "Printed output of a shell command run from the prompt box.",
    "span.ideContext": "Editor context (open file, selection) attached by the IDE extension.",
    "span.environmentContext": "Codex's block describing the working folder, shell, and date.",
    "span.userInstructionsEnvelope": "Codex's re-sent copy of the AGENTS.md instruction file.",
    "span.agentsMdBody": "The AGENTS.md file body that Codex pastes in front of a prompt.",
    "span.gatewayContext": "Context blocks the Hermes gateway adds around a relayed message.",
    "span.appInstructionBlocks": "Instruction blocks an app inserts (apps, skills, plugins, browser).",
    "span.othersArtifactContent": "Content of a shared page written by other people, inserted by the app.",
    "span.uploadedFilesBlock": "The list of uploaded files Cowork places before a typed message.",
    "span.codexExternalBlocks": "Context blocks the Codex app attaches (selected page parts, browser tabs, hook prompts).",
    "span.imageMarker": "A placeholder tag marking where an attached image sits.",
    "span.editorContextBlocks": "Context an editor or CLI attaches to a prompt (open files, project layout, git status, session context).",
    "span.pastedContent": "A <pasted_content> block. Its text moves to the pasted column and stays out of the typed text.",
    "span.outsideUserQuery": "The editor wraps the typed words in <user_query> tags. Only the words inside the tags are kept.",
    "span.outsideRealtimeInput": "In realtime voice mode, everything outside the <input> tags is context Codex added.",
    "span.filesPreamble": "The 'Files mentioned by the user' or 'In app browser' preamble Codex puts before the typed request.",
    "span.browserCommentWrapper": "Codex's page details around a browser comment. The comment Darrell typed and his request are kept.",
    "span.customInstructionWrapper": "ChatGPT's fixed sentences around custom instructions.",
    "span.groupChatWrapper": "The gateway's description of a group chat and the other agents' lines.",
    "span.channelPrefix": "The gateway's [channel=... kind=...] tag in front of a relayed message.",
    "span.relayContext": "Gateway text placed before the words 'User request:'.",
    "span.senderTag": "The gateway's [name | Slack user ...] or [Fx] tag saying who sent the message.",
    "span.replyQuote": "The gateway's [Replying to: ...] quote of the message being answered.",
    "ag.swarmWorkerSession": "An Antigravity swarm worker session driven by a coordinator or swarm board.",
    "ag.swarmBoardNotice": "A swarm board wakeup, [swarm] / [board] notice, or swarm assignment message.",
    "ag.systemNotice": "An Antigravity <SYSTEM_MESSAGE>, session hook notice, or auto-injected slash-command skill payload.",
    "ag.subagentMessage": "A message delivered from an Antigravity subagent or teammate into a parent session.",
    "ag.userMessage": "A genuine Darrell prompt inside a main or coordinator Antigravity session.",
    "teamup.agentBrief": "A headless cross-lab brief or subagent turn launched through teamup.",
    "teamup.humanBoardMessage": "An explicit human message posted on a local Teamup board.",
    "span.additionalMetadata": "Antigravity's <ADDITIONAL_METADATA> block with timestamps and mentioned-item expansions.",
    "span.userSettingsChange": "Antigravity's <USER_SETTINGS_CHANGE> notification block.",
    "span.voiceInstructions": "Antigravity's <voice_instructions> prompt block.",
    "span.skillBody": "An auto-injected <SKILL> instruction body expanded from a slash command.",
    "span.outsideUserRequest": "Antigravity wraps user text inside <USER_REQUEST> tags; metadata outside the tags is removed.",
}
