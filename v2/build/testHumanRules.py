"""Unit tests for shared human vs inter-agent attribution rules in humanRules.py."""

import sys
import unittest
from pathlib import Path

V2_ROOT = Path(__file__).resolve().parents[1]
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from build.humanRules import decide


class HumanRulesAttributionTests(unittest.TestCase):
    def test_codex_compaction_summary_is_not_darrell(self):
        row = {
            "product": "codex",
            "client": "codex-desktop",
            "role": "user",
            "kind": "message",
            "text": "This session is being continued from a previous conversation that ran out of context.",
            "source_flags": {"originator": "Codex Desktop"},
            "is_subagent": False,
        }
        res = decide(row)
        self.assertEqual(res["author"], "notDarrell")
        self.assertEqual(res["rule"], "codex.compactionSummary")

    def test_inter_agent_briefs_are_not_darrell_in_gym_ledger_and_codex(self):
        cases = [
            ("gymLedger", "Main Codex clarification: verify the lock order before patching."),
            ("gymLedger", "Read /Users/example/projects/active/demo/.teamup/brief.md in full and reply."),
            ("codex", "Message Type: NEW_TASK\nTask name: /root/desktop\nSender: /root\nPayload:\nInspect files"),
            ("claudeCode", "[Message] timestamp=2026-12-06T12:00:00Z sender=worker-1 content=Done"),
            ("claudeCode", "You have just started. Your assignment (recorded on the board as #1 for @worker): run checks"),
            ("claudeCode", "SubagentHandback: worker finished checking parsers"),
        ]
        for product, text in cases:
            with self.subTest(product=product, text=text[:40]):
                res = decide({
                    "product": product,
                    "client": product,
                    "role": "user",
                    "kind": "message",
                    "text": text,
                    "source_flags": {"origin": {"kind": "human"}},
                    "is_subagent": False,
                })
                self.assertEqual(res["author"], "notDarrell")
                self.assertEqual(res["rule"], "row.agentAuthoredOpener")

    def test_pure_teammate_or_task_envelope_is_not_darrell_even_with_human_origin(self):
        for text in [
            '<teammate-message teammate_id="researcher">Do not show this to the human.</teammate-message>',
            "<task-notification><task-id>bg-1</task-id><summary>Done</summary></task-notification>",
        ]:
            res = decide({
                "product": "claudeCode",
                "client": "claude-code",
                "role": "user",
                "kind": "message",
                "text": text,
                "source_flags": {"origin": {"kind": "human"}},
                "is_subagent": False,
            })
            self.assertEqual(res["author"], "notDarrell")
            self.assertIn(
                res["rule"],
                ("row.deliveredAgentOrTaskMessage", "row.agentAuthoredOpener"),
            )

    def test_genuine_human_prompts_remain_darrell(self):
        for product, text in [
            ("claudeCode", "Check why Trace Companion mislabels subagent prompts as YOU."),
            ("codex", "Compare the two SQLite backup implementations and keep the simpler one."),
            ("gymLedger", "Summarize the key differences between these two papers."),
        ]:
            with self.subTest(product=product):
                res = decide({
                    "product": product,
                    "client": product,
                    "role": "user",
                    "kind": "message",
                    "text": text,
                    "source_flags": {"originator": "Codex Desktop"} if product == "codex" else {},
                    "is_subagent": False,
                })
                self.assertEqual(res["author"], "darrell")

    def test_antigravity_053604_write_swift_slash_skill_injection_is_not_darrell(self):
        write_swift_payload = (
            "<USER_REQUEST>\n/write-swift\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\n"
            "The current local time is: 2026-11-30T05:36:04-07:00.\n\n"
            "The user has mentioned some items in the form @[ITEM]. "
            "Here is extra information about the items that were mentioned by the user, "
            "in the order that they appear:\n\n"
            "/write-swift is a [Slash Command]:\n"
            "<SKILL>The user has explicitly invoked the (write-swift) skill. "
            "You must strictly follow the instructions in this skill to process their request.\n"
            "# Write Swift\nModel state with value types.</SKILL>\n"
            "</ADDITIONAL_METADATA>"
        )
        for product in ("antigravity", "antigravityCli", "antigravityIde"):
            with self.subTest(product=product):
                res = decide({
                    "product": product,
                    "client": "cli",
                    "role": "user",
                    "kind": "message",
                    "text": write_swift_payload,
                    "source_flags": {"type": "USER_INPUT", "turnOrigin": "skill_injection", "slashCommand": "/write-swift"},
                    "is_subagent": False,
                })
                self.assertEqual(res["author"], "notDarrell")
                self.assertEqual(res["rule"], "ag.systemNotice")

                # Must STILL catch it even if source_flags has no turnOrigin hint
                res_raw = decide({
                    "product": product,
                    "client": "cli",
                    "role": "user",
                    "kind": "message",
                    "text": write_swift_payload,
                    "source_flags": {"type": "USER_INPUT"},
                    "is_subagent": False,
                })
                self.assertEqual(res_raw["author"], "notDarrell")
                self.assertEqual(res_raw["rule"], "ag.systemNotice")

    def test_antigravity_subagent_and_swarm_worker_sessions_are_never_darrell(self):
        # Swarm worker session (even if a USER_INPUT appears in that worker transcript)
        for product in ("antigravity", "antigravityCli", "antigravityIde"):
            with self.subTest(kind="swarm_worker", product=product):
                res = decide({
                    "product": product,
                    "client": "cli",
                    "role": "user",
                    "kind": "message",
                    "text": "<USER_REQUEST>\nstatus?\n</USER_REQUEST>",
                    "source_flags": {
                        "type": "USER_INPUT",
                        "turnOrigin": "swarm_worker",
                        "subagentRole": "monitor",
                        "isSwarmWorker": True,
                    },
                    "is_subagent": True,
                })
                self.assertEqual(res["author"], "notDarrell")
                self.assertEqual(res["rule"], "ag.swarmWorkerSession")
                self.assertEqual(res["via"], "swarm")

            with self.subTest(kind="invoke_subagent", product=product):
                res = decide({
                    "product": product,
                    "client": "cli",
                    "role": "system",
                    "kind": "context_injection",
                    "text": "[Message] timestamp=2026-12-10T12:32:47Z sender=11111111-2222-3333-4444-555555555501 content=Generate images",
                    "source_flags": {"type": "SYSTEM_MESSAGE", "turnOrigin": "subagent", "subagentRole": "image_gen"},
                    "is_subagent": True,
                })
                self.assertEqual(res["author"], "notDarrell")
                self.assertEqual(res["rule"], "row.subagentSession")
                self.assertEqual(res["via"], "subagent")

    def test_antigravity_coordinator_board_wakeups_subagent_messages_and_briefs_are_not_darrell(self):
        cases = [
            (
                "antigravityCli",
                "system",
                "context_injection",
                "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-30T07:55:22Z sender=system content=[swarm] new board message #6\n</SYSTEM_MESSAGE>",
                {"turnOrigin": "swarm_board"},
                "ag.swarmBoardNotice",
                "swarm",
            ),
            (
                "antigravityCli",
                "system",
                "context_injection",
                "<SYSTEM_MESSAGE>\n[board] the latest message is #7 (you have read up to #6).\n</SYSTEM_MESSAGE>",
                {},
                "ag.swarmBoardNotice",
                "swarm",
            ),
            (
                "antigravityCli",
                "user",
                "message",
                "<swarm_worker>You are trace-auditor, one agent in a swarm.</swarm_worker>",
                {},
                "ag.swarmBoardNotice",
                "swarm",
            ),
            (
                "antigravityCli",
                "system",
                "context_injection",
                "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-30T08:00:00Z sender=11111111-2222-3333-4444-555555555502 content=Audit done\n</SYSTEM_MESSAGE>",
                {"turnOrigin": "subagent"},
                "ag.subagentMessage",
                "subagent",
            ),
            (
                "antigravityIde",
                "user",
                "message",
                '<teammate-message teammate_id="verifier">Checks passed.</teammate-message>',
                {},
                "ag.subagentMessage",
                "subagent",
            ),
            (
                "antigravityCli",
                "system",
                "context_injection",
                "<SYSTEM_MESSAGE>\nThe following system message was injected by a SessionStart hook:\nHindsight context\n</SYSTEM_MESSAGE>",
                {"turnOrigin": "system_message"},
                "ag.systemNotice",
                "direct",
            ),
            (
                "antigravityCli",
                "user",
                "message",
                "<USER_REQUEST>\n/plan dgm\n\nYou were started by another agent through teamup. No human is watching this run.\n</USER_REQUEST>",
                {"turnOrigin": "agent_brief"},
                "teamup.agentBrief",
                "subagent",
            ),
            (
                "teamup",
                "user",
                "message",
                "Audit the warehouse build script and list every bug.",
                {"turnOrigin": "agent_brief"},
                "teamup.agentBrief",
                "subagent",
            ),
        ]
        for product, role, kind, text, flags, expected_rule, expected_via in cases:
            with self.subTest(product=product, expected_rule=expected_rule):
                res = decide({
                    "product": product,
                    "client": "cli",
                    "role": role,
                    "kind": kind,
                    "text": text,
                    "source_flags": flags,
                    "is_subagent": False,
                })
                self.assertEqual(res["author"], "notDarrell")
                self.assertEqual(res["rule"], expected_rule)
                self.assertEqual(res["via"], expected_via)

    def test_genuine_darrell_prompts_in_antigravity_coordinator_remain_darrell(self):
        coord_prompt = (
            "<USER_REQUEST>\n"
            "update github profile, personal website, and CV (if necessary) with trace companion, my latest public repo.\n"
            "</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\n"
            "The current local time is: 2026-11-30T05:31:07-07:00.\n"
            "</ADDITIONAL_METADATA>"
        )
        res = decide({
            "product": "antigravityCli",
            "client": "cli",
            "role": "user",
            "kind": "message",
            "text": coord_prompt,
            "source_flags": {"type": "USER_INPUT", "turnOrigin": "human"},
            "is_subagent": False,
        })
        self.assertEqual(res["author"], "darrell")
        self.assertEqual(res["rule"], "ag.userMessage")
        self.assertEqual(
            res["text_typed"],
            "update github profile, personal website, and CV (if necessary) with trace companion, my latest public repo.",
        )

        # Darrell prompt that also attaches a skill metadata expansion retains ONLY Darrell's typed prose
        prompt_with_skill = (
            "<USER_REQUEST>\n"
            "/example-target-dossier produce a dossier on Example Founder and Example Partner\n"
            "</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\n"
            "The user has mentioned some items in the form @[ITEM].\n"
            "/example-target-dossier is a [Slash Command]:\n"
            "<SKILL>Long skill instructions body.</SKILL>\n"
            "</ADDITIONAL_METADATA>"
        )
        res_skill = decide({
            "product": "antigravity",
            "client": "cli",
            "role": "user",
            "kind": "message",
            "text": prompt_with_skill,
            "source_flags": {"type": "USER_INPUT", "turnOrigin": "human"},
            "is_subagent": False,
        })
        self.assertEqual(res_skill["author"], "darrell")
        self.assertEqual(res_skill["rule"], "ag.userMessage")
        self.assertNotIn("<SKILL>", res_skill["text_typed"])
        self.assertIn("produce a dossier on Example Founder", res_skill["text_typed"])

    def test_wut_interview_answers_rejects_source_code_false_positives(self):
        # Genuine wut JSONL answered event is accepted as dialogAnswer.
        real_wut = (
            '{"interview":"11111111-2222-3333-4444-555555555503","seq":1,"ev":"interview_created"}\n'
            '{"interview":"11111111-2222-3333-4444-555555555503","seq":2,"ev":"answered",'
            '"answer":{"question_id":"macAccess","kind":"single","value":"a","skipped":false}}'
        )
        res_real = decide({
            "product": "codex",
            "client": "cli",
            "role": "tool",
            "kind": "tool_result",
            "text": real_wut,
            "source_flags": {},
            "is_subagent": False,
        })
        self.assertEqual(res_real["author"], "darrell")
        self.assertEqual(res_real["signal"], "dialogAnswer")
        self.assertEqual(res_real["rule"], "row.interviewAnswers")
        self.assertIn("macAccess", res_real["text_typed"])

        # Reading humanRules.py or CLI docs containing literal '"ev":"answered"' must NOT match.
        fake_source = (
            '294:         if \'"ev":"answered"\' in line:\n'
            '339:         if \'"ev":"answered"\' in text:\n'
            '  {"interview":"<uuid>","seq":2,"ev":"answered","answer":{...}}\n'
        )
        res_fake = decide({
            "product": "antigravity",
            "client": "cli",
            "role": "tool",
            "kind": "tool_result",
            "text": fake_source,
            "source_flags": {},
            "is_subagent": False,
        })
        self.assertEqual(res_fake["author"], "notDarrell")
        self.assertEqual(res_fake["signal"], "none")


if __name__ == "__main__":
    unittest.main()
