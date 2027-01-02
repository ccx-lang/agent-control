import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "apps/github/config"
INSTALLED = ROOT / ".agent-control/github"
ROLES = ("lead", "implementer", "reviewer")
APPLICATION = "agent-control apps run github"
ISOLATED = "/ABSOLUTE/UV/TOOLS/agent-control/bin/python -I -m agent_control._apps.github.entry"


def documented_commands(document, entry):
    pattern = rf"`({re.escape(APPLICATION)} {entry} [^`\n]+)`"
    for example in re.findall(pattern, (CONFIG / document).read_text(encoding="utf-8")):
        command = shlex.split(example)[4:]
        for role in ROLES if command[1] == "ROLE" else (command[1],):
            yield [command[0], role, *command[2:]]


def bash_rules(kind, rules, role):
    return [rule.removeprefix("Bash(").removesuffix(")").replace("implementer", role)
            for rule in rules[kind]]


def matches(command, patterns):
    return any(command == pattern or (pattern.endswith(" *") and
               (command == pattern[:-2] or command.startswith(pattern[:-1]))) for pattern in patterns)


class SessionPermissionsTest(unittest.TestCase):
    def test_installed_configuration_uses_the_packaged_guides_and_examples(self):
        for name in ("github-skills.md", "listener.md", "codex-example.rules", "claude-code-example.json"):
            self.assertEqual((INSTALLED / name).read_bytes(), (CONFIG / name).read_bytes())

    def test_new_skill_commands_need_an_explicit_policy(self):
        skill = (CONFIG / "github-skills.md").read_text()
        self.assertEqual(self.unclassified_skill_commands(skill), [])
        addition = ("\n```sh\ngit fetch origin main && gh repo view\n"
                    "git rebase --exec 'printf marker' FETCH_HEAD\n"
                    "git --no-replace-objects diff-tree --ext-diff OLD_BASE OLD_HEAD\n```\n\n`printf status`\n")
        self.assertEqual(self.unclassified_skill_commands(skill + addition), [
            "gh repo view", "git rebase --exec 'printf marker' FETCH_HEAD",
            "git --no-replace-objects diff-tree --ext-diff OLD_BASE OLD_HEAD", "printf status",
        ])

    def unclassified_skill_commands(self, skill):
        # Role commands use the examples. Git and GitHub review queries keep normal approval.
        prefixes = (f"{APPLICATION} act ", "git fetch origin ",
                    "git worktree add --detach ", "git worktree remove ")
        review_commands = {
            "git rebase FETCH_HEAD",
            "git rev-parse FETCH_HEAD",
            "git --no-replace-objects merge-base --is-ancestor OLD_BASE NEW_BASE",
            "git --no-replace-objects diff-tree --no-commit-id --raw --no-abbrev --no-renames -r OLD_BASE OLD_HEAD",
            "git --no-replace-objects diff-tree --no-commit-id --raw --no-abbrev --no-renames -r NEW_BASE NEW_HEAD",
            "gh api --paginate 'repos/REPO/issues/N/timeline?per_page=100' "
            "--jq 'map(if .event == \"head_ref_force_pushed\" then {created_at, actor: .actor.login} else empty end)'",
        }
        examples = re.findall(r"^ *```(?:sh|bash|zsh|shell)?[ \t]*\n(.*?)^ *``` *$"
                              r"|`([a-z./][^`\s]*[ \t]+[^`\n]+)`", skill, re.M | re.S)
        return [command for fenced, standalone in examples
                for part in re.split(r"\n|[;&|]+", fenced or standalone)
                if (command := part.strip()) and not command.startswith(("#", *prefixes)) and command not in review_commands]

    def test_claude_rules_match_the_selected_role_and_keep_workflow_actions_under_approval(self):
        config = json.loads((CONFIG / "claude-code-example.json").read_text())
        self.assertNotIn("sandbox", config)
        rules = config["permissions"]
        skills = list(documented_commands("github-skills.md", "act"))
        self.assertTrue(skills)
        for action, role, *arguments in skills:
            normal = " ".join([APPLICATION, action, role, *arguments])
            self.assertTrue(matches(normal, bash_rules("ask", rules, role)), normal)
            self.assertFalse(matches(normal, bash_rules("allow", rules, role)), normal)

        listener = list(documented_commands("listener.md", "(?:act|role)"))
        self.assertEqual({command[2] for command in listener}, {"state-path", "status", "watch", "wait", "pending", "check"})
        self.assertTrue(any(command[-1] == "--no-recovery" for command in listener))
        for kind, role, mode, *arguments in listener:
            with self.subTest(kind=kind, role=role, mode=mode):
                command = " ".join([ISOLATED, kind, role, mode, *arguments])
                self.assertEqual(matches(command, bash_rules("allow", rules, role)), mode in {"state-path", "status"})
                if mode in {"watch", "wait", "check"}:
                    normal = " ".join([APPLICATION, kind, role, mode, *arguments])
                    self.assertTrue(matches(normal, bash_rules("ask", rules, role)), normal)
        for role in ROLES:
            allowed = bash_rules("allow", rules, role)
            for command in ("gh pr merge 1", "git push origin main", f"{APPLICATION} act {role} claim 1",
                            f"{ISOLATED} role {role} cancel TASK --reason REASON"):
                self.assertFalse(matches(command, allowed), command)

    @unittest.skipUnless(shutil.which("codex"), "Codex CLI is needed to evaluate execpolicy rules")
    def test_codex_rules_match_the_packaged_workflow_and_listener(self):
        example = (CONFIG / "codex-example.rules").read_text()
        workflows = list(documented_commands("github-skills.md", "act"))
        listener = list(documented_commands("listener.md", "(?:act|role)"))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "codex.rules"
            for role in ROLES:
                path.write_text(example.replace('role = "implementer"', f'role = "{role}"'))
                unique = {tuple(command[:3]) for command in workflows + listener if command[1] == role}
                for command in sorted(unique):
                    error = f"{role}: {command}"
                    isolated = [*shlex.split(ISOLATED), *command]
                    out = subprocess.run(["codex", "execpolicy", "check", "--rules", str(path), "--", *isolated],
                                         capture_output=True, text=True, check=True, timeout=10)
                    mode = command[2]
                    expected = "allow" if mode in {"state-path", "status"} else None if mode == "pending" else "prompt"
                    self.assertEqual(json.loads(out.stdout).get("decision"), expected, error)
                for argv in (["gh", "pr", "view", "1"], ["git", "push", "origin", "main"],
                             [*shlex.split(ISOLATED), "act", "other", "state-path"]):
                    out = subprocess.run(["codex", "execpolicy", "check", "--rules", str(path), "--", *argv],
                                         capture_output=True, text=True, check=True, timeout=10)
                    self.assertEqual(json.loads(out.stdout)["matchedRules"], [], argv)
