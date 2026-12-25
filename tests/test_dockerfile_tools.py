from __future__ import annotations

import unittest
from pathlib import Path
import tomllib


ROOT = Path(__file__).resolve().parents[1]


def _installed_commands() -> dict[str, str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return project["project"]["scripts"]


class DockerfileToolsTests(unittest.TestCase):
    def test_every_installed_command_runs_the_module_named_after_it(self) -> None:
        commands = _installed_commands()
        expected = {}
        for command in commands:
            self.assertTrue(command.startswith("review-agent-"), command)
            name = command.removeprefix("review-agent-").replace("-", "_")
            expected[command] = f"review_agent.cli.{name}:main"
        # The one historical name: it inspects stored records.
        expected["review-agent-memory"] = "review_agent.cli.records:main"
        self.assertEqual(expected, commands)

        self.assertEqual(
            sorted(
                target.partition(":")[0].rpartition(".")[2]
                for target in commands.values()
            ),
            sorted(
                path.stem
                for path in (ROOT / "src" / "review_agent" / "cli").glob("*.py")
                if path.name != "__init__.py"
            ),
        )

    def test_container_keeps_stable_operator_command_names(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        commands = set(_installed_commands())

        self.assertLessEqual(
            {
                "review-agent-memory",
                "review-agent-admin",
                "review-agent-github-app-worker",
                "review-agent-github-gateway",
            },
            commands,
        )
        self.assertNotIn("review-agent-database", commands)
        self.assertNotIn("review-agent-database", dockerfile)
        # Compose files and the Helm chart call the commands in /usr/local/bin.
        self.assertIn(
            "ln -s /opt/hermes/.venv/bin/review-agent-* /usr/local/bin/", dockerfile
        )

    def test_container_installs_the_pinned_python_dependencies(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn(
            "COPY --chown=root:root requirements.txt /opt/review-agent-requirements.txt",
            dockerfile,
        )
        self.assertIn(
            "uv pip install --no-config --no-cache --python /opt/hermes/.venv/bin/python \\\n"
            "        --requirement /opt/review-agent-requirements.txt \\\n"
            "        --requirement /opt/review-agent-hermes-requirements.txt",
            dockerfile,
        )

    def test_docker_build_context_excludes_python_bytecode(self) -> None:
        lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()

        # Later lines win, so every exclusion must follow the last include.
        self.assertEqual("*", lines[0])
        last_include = max(
            index for index, line in enumerate(lines) if line.startswith("!")
        )
        for exclusion in (
            "src/review_agent/_build.json",
            "**/__pycache__/",
            "**/*.py[cod]",
        ):
            self.assertGreater(lines.index(exclusion), last_include, exclusion)

    def test_container_refreshes_base_security_without_installing_tools(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn("apt-get -o Acquire::Retries=3 upgrade", dockerfile)
        self.assertNotIn("apt-get -o Acquire::Retries=3 install", dockerfile)
        self.assertIn("/usr/local/lib/node_modules/npm", dockerfile)

    def test_container_records_the_pinned_hermes_base_for_contracts(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn("ARG HERMES_IMAGE=", dockerfile)
        self.assertRegex(
            dockerfile,
            r"FROM \$\{HERMES_IMAGE\}\s+ARG HERMES_IMAGE\s+"
            r"ENV REVIEW_AGENT_HERMES_IMAGE=\$\{HERMES_IMAGE\}",
        )


if __name__ == "__main__":
    unittest.main()
