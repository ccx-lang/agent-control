import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
ROLES = ("lead", "implementer", "reviewer")
ACT = "python3 .github/agent-control/act.py"
CLAUDE_EXAMPLE = ROOT / ".github/agent-control/claude-settings.example.json"


class SessionPermissionsTest(unittest.TestCase):
    def setUp(self):
        settings = json.loads(CLAUDE_EXAMPLE.read_text(encoding="utf-8"))
        self.settings = settings
        self.commands = [
            rule[len("Bash("):-1] for rule in settings["permissions"]["allow"] if rule.startswith("Bash(")
        ]

    def is_allowed(self, command):
        return any(command == pattern or
                   (pattern.endswith(" *") and
                    (command == pattern[:-2] or command.startswith(pattern[:-1])))
                   for pattern in self.commands)

    def test_documented_workflow_commands_match_the_bash_rules(self):
        skill = (ROOT / ".github/agent-control/github-skills.md").read_text(encoding="utf-8")
        self.assertEqual(self.unmatched_skill_commands(skill), [])

    def unmatched_skill_commands(self, skill):
        # Inline examples have a program and arguments. A bare command name in prose is a reference.
        blocks = re.findall(r"^ *```(?:sh|bash|zsh|shell)?[ \t]*\n(.*?)^ *``` *$|`([a-z./][^`\s]*[ \t]+[^`\n]+)`",
                            skill, re.M | re.S)
        self.assertTrue(blocks)
        unmatched = []
        for fenced, standalone in blocks:
            for command in re.split(r"\n|[;&|]+", fenced or standalone):
                command = command.strip()
                if not command or command.startswith("#"):
                    continue
                for role in ROLES if " ROLE " in command else (None,):
                    selected = command.replace(" ROLE ", f" {role} ") if role else command
                    if not self.is_allowed(selected):
                        unmatched.append(selected)
        return unmatched

    def test_new_program_in_skill_is_checked(self):
        skill = (ROOT / ".github/agent-control/github-skills.md").read_text(encoding="utf-8")
        addition = "\n```sh\ngit fetch origin main && gh repo view\n```\n\n`printf status`\n\n查看 `gh issue view 45`。\n"
        self.assertEqual(self.unmatched_skill_commands(skill + addition),
                         ["gh repo view", "printf status", "gh issue view 45"])

    def test_claude_listener_can_write_the_default_user_state_directory(self):
        self.assertEqual(self.settings["sandbox"]["filesystem"]["allowWrite"], ["~/.local/state/agent-control"])

    def test_listener_examples_match_all_roles(self):
        guide = (ROOT / ".github/agent-control/listener.md").read_text(encoding="utf-8")
        commands = re.findall(r"`((?:agent-control \.github/agent-control/ROLE\.py|"
                              r"python3 \.github/agent-control/act\.py ROLE) [^`\n]+)`", guide)
        actions = {command.split()[2 if command.startswith("agent-control ") else 3] for command in commands}
        self.assertEqual(actions, {"state-path", "status", "watch", "check", "pending", "wait"})
        self.assertTrue(any(command.endswith(" --no-recovery") for command in commands))
        for command in commands:
            for role in ROLES:
                with self.subTest(command=command, role=role):
                    self.assertTrue(self.is_allowed(command.replace("ROLE", role)))

    def test_sandbox_configuration_does_not_preapprove_generic_runners(self):
        sandbox = self.settings["sandbox"]
        self.assertIs(sandbox["enabled"], True)
        self.assertIs(sandbox["failIfUnavailable"], True)
        self.assertIs(sandbox["autoAllowBashIfSandboxed"], False)
        self.assertIs(sandbox["allowUnsandboxedCommands"], False)
        self.assertFalse(sandbox.get("excludedCommands"))
        self.assertFalse(sandbox.get("network", {}).get("allowedDomains"))
        for role in ROLES:
            self.assertFalse(self.is_allowed(f"agent-control .github/agent-control/{role}.py cancel TASK --reason REASON"))
        for command in (
            f"{ACT} reviewer merge 1",
            f"{ACT} implementer approve 1",
            "python3 -B .github/agent-control/act.py implementer claim 1",
            "python3 .github/agent-control/github_app.py implementer gh repo view",
            "gh pr merge 1",
            "git push origin main",
        ):
            self.assertFalse(self.is_allowed(command), command)
