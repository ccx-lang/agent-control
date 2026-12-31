import ast
import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
ROLES = ("lead", "implementer", "reviewer")
ACT = "python3 .github/agent-control/act.py"


class SessionPermissionsTest(unittest.TestCase):
    def setUp(self):
        settings = json.loads((ROOT / ".claude/settings.json").read_text(encoding="utf-8"))
        self.settings = settings
        self.commands = [
            rule[len("Bash("):-1] for rule in settings["permissions"]["allow"] if rule.startswith("Bash(")
        ]

    def is_allowed(self, command):
        return any(command == pattern or
                   (pattern.endswith(" *") and command.startswith(pattern[:-1]))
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

    def test_codex_prompts_for_canonical_and_reviewed_git_spellings(self):
        rules = (ROOT / ".codex/rules/agent-control.rules").read_text(encoding="utf-8")
        prefixes = [ast.literal_eval(keyword.value) for statement in ast.parse(rules).body
                    for keyword in statement.value.keywords if keyword.arg == "pattern"]
        for command in ("git push origin main", "git -C . push origin main", "git --no-pager push",
                        "gh repo view", "/opt/homebrew/bin/gh repo view", "/usr/local/bin/gh repo view"):
            with self.subTest(command=command):
                words = command.split()
                self.assertTrue(any(len(words) >= len(prefix) and all(
                    word in option if isinstance(option, list) else word == option
                    for word, option in zip(words, prefix)
                ) for prefix in prefixes))

    def test_listener_uses_the_default_user_state_scope_in_both_profiles(self):
        state_dir = "~/.local/state/agent-control"
        self.assertEqual(self.settings["sandbox"]["filesystem"]["allowWrite"], [state_dir])
        codex = (ROOT / ".codex/config.toml").read_text(encoding="utf-8")
        self.assertIn(f'"{state_dir}" = "write"', codex)
        doc = (ROOT / "docs/github-collaboration.md").read_text(encoding="utf-8")
        self.assertIn('"$HOME/.local/state/agent-control/OWNER/REPO/implementer.sqlite3"', doc)
        self.assertRegex(doc, r"codex-monitor --watch[^\n]+-- \\\n\s+agent-control ")

    def test_listener_examples_match_all_roles(self):
        doc = (ROOT / "docs/github-collaboration.md").read_text(encoding="utf-8")
        commands = re.findall(r"(agent-control \.github/agent-control/implementer\.py [^`\n]+)", doc)
        self.assertEqual({command.split()[2] for command in commands}, {"check", "watch", "task"})
        watch = next(command for command in commands if " watch " in command)
        commands.extend([watch.replace(" watch ", " wait --timeout 120 "),
                         watch.replace(" watch ", " pending ")])
        for command in commands:
            for role in ROLES:
                with self.subTest(command=command, role=role):
                    self.assertTrue(self.is_allowed(command.replace("implementer", role)))

    def test_sandbox_configuration_does_not_preapprove_generic_runners(self):
        sandbox = self.settings["sandbox"]
        self.assertIs(sandbox["enabled"], True)
        self.assertIs(sandbox["failIfUnavailable"], True)
        self.assertIs(sandbox["autoAllowBashIfSandboxed"], False)
        self.assertIs(sandbox["allowUnsandboxedCommands"], False)
        self.assertFalse(sandbox.get("excludedCommands"))
        self.assertFalse(sandbox.get("network", {}).get("allowedDomains"))
        for command in (
            f"{ACT} reviewer merge 1",
            f"{ACT} implementer approve 1",
            "python3 -B .github/agent-control/act.py implementer claim 1",
            "python3 .github/agent-control/github_app.py implementer gh repo view",
            "gh pr merge 1",
            "git push origin main",
        ):
            self.assertFalse(self.is_allowed(command), command)

        profile = (ROOT / ".codex/config.toml").read_text(encoding="utf-8")
        self.assertRegex(profile, r'(?m)^extends = ":workspace"$')
        self.assertRegex(profile, r"(?m)^network_proxy = true$")
        self.assertNotRegex(profile, r'danger-full-access|(?m:^sandbox_mode\s*=)')

        rules = (ROOT / ".codex/rules/agent-control.rules").read_text(encoding="utf-8")
        statements = ast.parse(rules).body
        self.assertTrue(statements)
        for statement in statements:
            call = statement.value
            self.assertEqual(call.func.id, "prefix_rule")
            decision = next(keyword.value for keyword in call.keywords if keyword.arg == "decision")
            self.assertIn(ast.literal_eval(decision), {"prompt", "forbidden"})
