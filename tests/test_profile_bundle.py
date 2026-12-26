from __future__ import annotations

import importlib.util
import json
import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
PROFILE_SOURCE = ROOT / "profiles" / "default-standard"
PLUGIN_SOURCE = ROOT / "src" / "review_agent"
HERMES_IMAGE = "nousresearch/hermes-agent:test@sha256:" + "1" * 64
# Every deployment names its review model; tests use a neutral one.
TEST_MODEL = "test-review-model"


def load_installer():
    spec = importlib.util.spec_from_file_location(
        "review_agent_profile_installer", ROOT / "hermes" / "install.py"
    )
    if spec is None or spec.loader is None:
        raise AssertionError("could not load the profile installer")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
        and "__pycache__" not in path.parts
        and path.suffix not in {".pyc", ".pyo"}
    }


class ProfileBundleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.install = load_installer()

    def test_installer_replaces_managed_trees_and_ignores_bytecode(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            target = root / "target"
            (source / "__pycache__").mkdir(parents=True)
            (source / "operator_application.py").write_text(
                "OWNER = 'postgresql'\n", encoding="utf-8"
            )
            (source / "__pycache__" / "operator_application.cpython-313.pyc").write_bytes(
                b"stale"
            )
            (target / "__pycache__").mkdir(parents=True)
            (target / "old_module.py").write_text("OWNER = 'retired'\n", encoding="utf-8")
            (target / "__pycache__" / "old_module.cpython-313.pyc").write_bytes(b"old")

            self.install.copy_managed_tree(source, target)

            self.assertEqual(
                "OWNER = 'postgresql'\n",
                (target / "operator_application.py").read_text(encoding="utf-8"),
            )
            self.assertFalse((target / "old_module.py").exists())
            self.assertFalse((target / "__pycache__").exists())

    def test_managed_config_uses_only_the_explicit_environment(self) -> None:
        supplied = {
            "REVIEW_AGENT_MODEL_PROVIDER": "anthropic",
            "REVIEW_AGENT_MODEL": "vendor/claude-sonnet-4-6@review",
            "REVIEW_AGENT_REASONING_EFFORT": "high",
        }
        conflicting = {
            "REVIEW_AGENT_MODEL_PROVIDER": "ambient-provider",
            "REVIEW_AGENT_MODEL": "ambient-model",
            "REVIEW_AGENT_REASONING_EFFORT": "invalid",
        }

        with mock.patch.dict(os.environ, conflicting, clear=True):
            config, _ = self.install.review_contract.render_managed_config(
                self.install.review_contract.locate_behavior_inputs().config,
                environment=supplied,
            )

        self.assertEqual("anthropic", config["model"]["provider"])
        self.assertEqual(
            "vendor/claude-sonnet-4-6@review", config["model"]["default"]
        )
        self.assertEqual("high", config["agent"]["reasoning_effort"])

    def load_installed_contract(self, hermes_home: Path):
        with mock.patch.dict(
            os.environ,
            {"REVIEW_AGENT_HERMES_IMAGE": HERMES_IMAGE, "REVIEW_AGENT_MODEL": TEST_MODEL},
        ):
            return self.install.review_contract.load_installed_contract(hermes_home)

    def run_installer(
        self,
        hermes_home: Path,
        *arguments: str,
        profiles_source: Path | None = None,
        profile_environment: str | None = "default-standard",
        deployment_environment: dict[str, str] | None = None,
    ) -> int:
        located = self.install.review_contract.locate_behavior_inputs()
        with (
            mock.patch.dict(
                os.environ,
                {
                    **(
                        {"REVIEW_AGENT_PROFILE": profile_environment}
                        if profile_environment is not None
                        else {}
                    ),
                    "REVIEW_AGENT_HERMES_IMAGE": HERMES_IMAGE,
                    "REVIEW_AGENT_MODEL": TEST_MODEL,
                    **(deployment_environment or {}),
                },
                clear=True,
            ),
            mock.patch.object(self.install, "HERMES_HOME", hermes_home),
            mock.patch.object(
                self.install.review_contract,
                "locate_behavior_inputs",
                return_value=replace(
                    located, profiles=profiles_source or located.profiles
                ),
            ),
            mock.patch.object(
                sys,
                "argv",
                [str(ROOT / "hermes" / "install.py"), *arguments],
            ),
        ):
            result = self.install.main()

        return result

    def assert_profile_assets_installed(self, hermes_home: Path) -> None:
        self.assertEqual(
            (PROFILE_SOURCE / "SOUL.md").read_bytes(),
            (hermes_home / "SOUL.md").read_bytes(),
        )
        self.assertEqual(
            (PROFILE_SOURCE / "workspace" / "AGENTS.md").read_bytes(),
            (hermes_home / "workspace" / "AGENTS.md").read_bytes(),
        )
        self.assertEqual(
            tree_bytes(PROFILE_SOURCE / "skills" / "review-agent-pr"),
            tree_bytes(hermes_home / "skills" / "review-agent-pr"),
        )
        self.assertEqual(
            tree_bytes(PROFILE_SOURCE / "skills" / "review-agent-docs"),
            tree_bytes(hermes_home / "skills" / "review-agent-docs"),
        )

    def test_installer_copies_fixed_profile_and_plugin_byte_for_byte(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            hermes_home = Path(temp) / "hermes-home"
            hermes_home.mkdir()
            original_config = (
                "{\n"
                '  "model": {"default": "stale-model"},\n'
                '  "operator": {"keep": true}\n'
                "}\n"
            )
            (hermes_home / "config.yaml").write_text(
                original_config,
                encoding="utf-8",
            )
            first = self.run_installer(hermes_home)

            self.assertEqual(0, first)
            self.assert_profile_assets_installed(hermes_home)
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(hermes_home)}):
                self.assertEqual(
                    (PROFILE_SOURCE / "skills" / "review-agent-pr" / "JAVA.md").read_text(encoding="utf-8"),
                    self.install.review_contract.load_installed_java_guidance(),
                )
            self.assertEqual(
                tree_bytes(PLUGIN_SOURCE),
                tree_bytes(hermes_home / "plugins" / "review_agent_tools"),
            )
            installed_config_bytes = (hermes_home / "config.yaml").read_bytes()
            _, expected_config_bytes = (
                self.install.review_contract.render_managed_config(
                    self.install.review_contract.locate_behavior_inputs().config,
                    environment={"REVIEW_AGENT_HERMES_IMAGE": HERMES_IMAGE, "REVIEW_AGENT_MODEL": TEST_MODEL},
                )
            )
            self.assertEqual(expected_config_bytes, installed_config_bytes)
            installed_config = installed_config_bytes.decode("utf-8")
            self.assertEqual(
                ["review-agent-tools"],
                self.install.load_yaml(hermes_home / "config.yaml")["plugins"][
                    "enabled"
                ],
            )
            self.assertNotIn("stale-model", installed_config)
            self.assertNotIn("operator:\n", installed_config)
            self.assertEqual(
                original_config,
                (hermes_home / "config.yaml.before-review-agent").read_text(
                    encoding="utf-8"
                ),
            )
            self.assertTrue((hermes_home / ".no-bundled-skills").exists())
            receipt = json.loads(
                (hermes_home / ".review-agent-profile.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual("default-standard", receipt["contract"]["profile"])
            self.assertEqual(["review-agent-pr", "review-agent-docs"], receipt["skills"])
            self.assertEqual(2, receipt["schema_version"])
            self.assertEqual(HERMES_IMAGE, receipt["contract"]["hermes_image"])
            self.assertTrue(receipt["files"])
            self.assertNotIn("files", receipt["contract"])
            (hermes_home / "skills" / "review-agent-pr" / "stale.txt").write_text(
                "stale", encoding="utf-8"
            )
            (hermes_home / "plugins" / "review_agent_tools" / "stale.py").write_text(
                "stale = True\n", encoding="utf-8"
            )

            repeated = self.run_installer(
                hermes_home,
            )

            self.assertEqual(0, repeated)
            self.assert_profile_assets_installed(hermes_home)
            self.assertEqual(
                tree_bytes(PLUGIN_SOURCE),
                tree_bytes(hermes_home / "plugins" / "review_agent_tools"),
            )

    def test_receipt_detects_installed_behavior_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            hermes_home = Path(temp) / "hermes-home"
            installed = self.run_installer(hermes_home)

            self.assertEqual(0, installed)
            contract = self.load_installed_contract(hermes_home)
            self.assertEqual("default-standard", contract.profile)

            (hermes_home / "SOUL.md").write_text(
                "# Changed outside the selected profile\n", encoding="utf-8"
            )
            with self.assertRaisesRegex(
                self.install.review_contract.ReviewContractError,
                "do not match the receipt",
            ):
                self.load_installed_contract(hermes_home)

    def test_client_rejects_skill_override_outside_verified_profile(self) -> None:
        from review_agent.hermes.chat import HermesChatClient, HermesChatSettings
        from review_agent.review.contract import ReviewContractError

        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "hermes-home"
            self.assertEqual(0, self.run_installer(home))
            override = Path(temp) / "SKILL.md"
            installed = home / "skills" / "review-agent-pr" / "SKILL.md"
            override.write_bytes(installed.read_bytes())
            settings = HermesChatSettings(
                endpoint="http://127.0.0.1:8642/v1/review-agent/review",
                bearer_token="fixture",
                skill_path=override,
                documentation_skill_path=home / "skills" / "review-agent-docs" / "SKILL.md",
            )
            with mock.patch.dict(os.environ, {
                "HERMES_HOME": str(home), "REVIEW_AGENT_HERMES_IMAGE": HERMES_IMAGE,
            }):
                HermesChatClient(settings)
                override.write_text("Another profile.")
                with self.assertRaisesRegex(ReviewContractError, "review-agent-pr"):
                    HermesChatClient(settings)

    def test_installed_contract_accepts_the_supported_image_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            hermes_home = Path(temp) / "hermes-home"
            self.assertEqual(0, self.run_installer(hermes_home))

            with mock.patch.dict(
                os.environ,
                {"HERMES_IMAGE": HERMES_IMAGE, "REVIEW_AGENT_MODEL": TEST_MODEL},
                clear=True,
            ):
                contract = self.install.review_contract.load_installed_contract(
                    hermes_home
                )

            self.assertEqual(HERMES_IMAGE, contract.hermes_image)

    def test_packaged_and_installed_files_resolve_to_the_same_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            hermes_home = Path(temp) / "hermes-home"
            installed = self.run_installer(hermes_home)
            self.assertEqual(0, installed)

            with mock.patch.dict(
                os.environ,
                {"REVIEW_AGENT_HERMES_IMAGE": HERMES_IMAGE, "REVIEW_AGENT_MODEL": TEST_MODEL},
            ):
                packaged_contract = (
                    self.install.review_contract.load_packaged_contract(
                        "default-standard",
                        environment={"REVIEW_AGENT_HERMES_IMAGE": HERMES_IMAGE, "REVIEW_AGENT_MODEL": TEST_MODEL},
                    )
                )

            self.assertEqual(self.load_installed_contract(hermes_home), packaged_contract)

    def test_default_inputs_follow_the_layout_of_the_running_package(self) -> None:
        contract = self.install.review_contract
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp).resolve() / "image"
            image.mkdir()
            (image / "config.yaml").write_text("", encoding="utf-8")
            with mock.patch.object(contract, "_IMAGE_BOOTSTRAP", image):
                # An image bootstrap on the same machine does not capture a
                # package that runs from a checkout.
                checkout = contract.locate_behavior_inputs()
                with mock.patch.object(contract, "source_checkout", return_value=None):
                    in_image = contract.locate_behavior_inputs()
            named = contract.locate_behavior_inputs(image)

        # A checkout keeps the managed config and the profiles apart.
        self.assertEqual(
            contract.BehaviorInputs(
                config=ROOT / "hermes" / "config.yaml",
                profiles=ROOT / "profiles",
                package=PLUGIN_SOURCE,
            ),
            checkout,
        )
        # An installed package takes config and profiles from the image, and
        # so does a caller that names one directory holding both.
        self.assertEqual(
            contract.BehaviorInputs(
                config=image / "config.yaml",
                profiles=image / "profiles",
                package=PLUGIN_SOURCE,
            ),
            in_image,
        )
        self.assertEqual(in_image, named)

    def test_missing_inputs_name_the_location_that_applies(self) -> None:
        contract = self.install.review_contract
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            with (
                mock.patch.object(contract, "_IMAGE_BOOTSTRAP", root / "image"),
                mock.patch.object(contract, "source_checkout", return_value=None),
                self.assertRaises(contract.ReviewContractError) as installed,
            ):
                contract.locate_behavior_inputs()
            with (
                mock.patch.object(contract, "source_checkout", return_value=root),
                self.assertRaises(contract.ReviewContractError) as checkout,
            ):
                contract.locate_behavior_inputs()

        self.assertIn(str(root / "image"), str(installed.exception))
        self.assertIn(str(root / "hermes"), str(checkout.exception))

    def test_model_overrides_are_rendered_into_one_review_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            hermes_home = Path(temp) / "hermes-home"
            overrides = {
                "REVIEW_AGENT_MODEL_PROVIDER": "anthropic",
                "REVIEW_AGENT_MODEL": "vendor/claude-sonnet-4-6@review",
                "REVIEW_AGENT_REASONING_EFFORT": "high",
            }
            with mock.patch.dict(os.environ, overrides):
                installed = self.run_installer(
                    hermes_home,
                    deployment_environment=overrides,
                )
                self.assertEqual(0, installed)
                packaged = self.install.review_contract.load_packaged_contract(
                    "default-standard",
                    environment={
                        "REVIEW_AGENT_HERMES_IMAGE": HERMES_IMAGE,
                        **overrides,
                    },
                )
                installed_contract = self.load_installed_contract(hermes_home)

            self.assertEqual(packaged, installed_contract)
            self.assertEqual("anthropic", packaged.model_provider)
            self.assertEqual("vendor/claude-sonnet-4-6@review", packaged.model)
            self.assertEqual("high", packaged.reasoning_effort)
            installed_config = self.install.load_yaml(hermes_home / "config.yaml")
            self.assertEqual("anthropic", installed_config["model"]["provider"])
            self.assertEqual(
                "vendor/claude-sonnet-4-6@review",
                installed_config["model"]["default"],
            )
            self.assertEqual("high", installed_config["agent"]["reasoning_effort"])

    def test_model_override_is_quoted_as_one_yaml_scalar(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            hermes_home = Path(temp) / "hermes-home"
            overrides = {"REVIEW_AGENT_MODEL": "model-a # retained"}
            with mock.patch.dict(os.environ, overrides):
                installed = self.run_installer(
                    hermes_home,
                    deployment_environment=overrides,
                )
                packaged = self.install.review_contract.load_packaged_contract(
                    "default-standard",
                    environment={
                        "REVIEW_AGENT_HERMES_IMAGE": HERMES_IMAGE,
                        **overrides,
                    },
                )

            self.assertEqual(0, installed)
            self.assertEqual(
                "model-a # retained",
                self.install.load_yaml(hermes_home / "config.yaml")["model"]["default"],
            )
            self.assertEqual(packaged, self.load_installed_contract(hermes_home))

    def test_a_deployment_without_a_review_model_fails_before_installation(self) -> None:
        # No packaged model stands in for one the deployment did not name.
        for missing in ("", "   "):
            with self.subTest(model=missing), tempfile.TemporaryDirectory() as temp:
                hermes_home = Path(temp) / "hermes-home"
                errors = io.StringIO()
                with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit):
                    self.run_installer(
                        hermes_home,
                        deployment_environment={"REVIEW_AGENT_MODEL": missing},
                    )
                self.assertIn("REVIEW_AGENT_MODEL must name the review model", errors.getvalue())
                self.assertFalse((hermes_home / "config.yaml").exists())

    def test_invalid_reasoning_effort_fails_before_installation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            hermes_home = Path(temp) / "hermes-home"
            with self.assertRaises(SystemExit):
                self.run_installer(
                    hermes_home,
                    deployment_environment={"REVIEW_AGENT_REASONING_EFFORT": "fastest"},
                )

    def test_redeploy_restores_source_controlled_soul_and_agents(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            hermes_home = Path(temp) / "hermes-home"

            installed = self.run_installer(hermes_home)
            self.assertEqual(0, installed)

            soul_target = hermes_home / "SOUL.md"
            agents_target = hermes_home / "workspace" / "AGENTS.md"
            soul_target.write_bytes(b"operator soul\n")
            agents_target.write_bytes(b"operator agents\n")

            repeated = self.run_installer(hermes_home)

            self.assertEqual(0, repeated)
            self.assertEqual(
                (PROFILE_SOURCE / "SOUL.md").read_bytes(), soul_target.read_bytes()
            )
            self.assertEqual(
                (PROFILE_SOURCE / "workspace" / "AGENTS.md").read_bytes(),
                agents_target.read_bytes(),
            )
            self.assertEqual(
                b"operator agents\n",
                (hermes_home / "workspace" / "AGENTS.md.before-review-agent").read_bytes(),
            )

    def test_selected_profile_survives_redeploy_and_removes_unlisted_skills(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            profiles = root / "profiles"
            default = profiles / "default-standard"
            shutil.copytree(PROFILE_SOURCE, default)
            custom = profiles / "team-standard"
            shutil.copytree(default, custom)
            extra = default / "skills" / "extra-guidance"
            extra.mkdir()
            (extra / "SKILL.md").write_text("# Extra guidance\n", encoding="utf-8")
            (default / "profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "skills": ["review-agent-pr", "review-agent-docs", "extra-guidance"],
                    }
                ),
                encoding="utf-8",
            )
            (custom / "skills" / "review-agent-pr" / "JAVA.md").write_text(
                "# Team Java guidance\n", encoding="utf-8",
            )
            (custom / "SOUL.md").write_text(
                "# Team reviewer\n\nAnswer review explanations in Swedish.\n",
                encoding="utf-8",
            )
            (custom / "workspace" / "AGENTS.md").write_text(
                "# Team review rules\n\nUse concise Swedish explanations.\n",
                encoding="utf-8",
            )
            (custom / "profile.json").write_text(
                json.dumps({"schema_version": 1, "skills": ["review-agent-pr", "review-agent-docs"]}),
                encoding="utf-8",
            )
            hermes_home = root / "hermes-home"

            initial = self.run_installer(
                hermes_home,
                profiles_source=profiles,
            )
            self.assertTrue((hermes_home / "skills" / "extra-guidance").is_dir())
            selected = self.run_installer(
                hermes_home,
                "--profile",
                "team-standard",
                profiles_source=profiles,
                profile_environment=None,
            )
            repeated = self.run_installer(
                hermes_home,
                profiles_source=profiles,
                profile_environment=None,
            )

            self.assertEqual((0, 0, 0), (initial, selected, repeated))
            self.assertIn(
                "Answer review explanations in Swedish.",
                (hermes_home / "SOUL.md").read_text(encoding="utf-8"),
            )
            self.assertIn(
                "Use concise Swedish explanations.",
                (hermes_home / "workspace" / "AGENTS.md").read_text(
                    encoding="utf-8"
                ),
            )
            self.assertFalse((hermes_home / "skills" / "extra-guidance").exists())
            receipt = json.loads(
                (hermes_home / ".review-agent-profile.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual("team-standard", receipt["contract"]["profile"])
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(hermes_home)}):
                self.assertEqual(
                    "# Team Java guidance\n",
                    self.install.review_contract.load_installed_java_guidance(),
                )

    def test_profile_contract_rejects_unknown_and_runtime_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            profiles = Path(temp) / "profiles"
            custom = profiles / "unsafe-profile"
            shutil.copytree(PROFILE_SOURCE, custom)
            manifest = json.loads(
                (custom / "profile.json").read_text(encoding="utf-8")
            )
            manifest["platform_toolsets"] = {"webhook": ["terminal"]}
            (custom / "profile.json").write_text(
                json.dumps(manifest), encoding="utf-8"
            )

            with self.assertRaisesRegex(
                self.install.ProfileError,
                "may define only schema_version and skills",
            ):
                self.install.load_profile(
                    "unsafe-profile", profiles=profiles, required_skills=()
                )
            with self.assertRaisesRegex(
                self.install.ProfileError, "lower-case words"
            ):
                self.install.load_profile(
                    "../unsafe-profile", profiles=profiles, required_skills=()
                )
            with self.assertRaisesRegex(
                self.install.ProfileError, "unknown review profile"
            ):
                self.install.load_profile(
                    "missing-profile", profiles=profiles, required_skills=()
                )

            (custom / "profile.json").write_text(
                json.dumps({"schema_version": 1, "skills": ["review-agent-docs"]}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(
                self.install.ProfileError, "missing required review skill"
            ):
                self.install.load_profile(
                    "unsafe-profile",
                    profiles=profiles,
                    required_skills=("review-agent-pr",),
                )

    def test_installer_reports_missing_inputs_as_a_usage_error(self) -> None:
        contract = self.install.review_contract
        for arguments, code in ((["--help"], 0), ([], 2)):
            with tempfile.TemporaryDirectory() as temp:
                checkout = Path(temp) / "checkout"
                checkout.mkdir()
                home = Path(temp) / "hermes-home"
                stderr = io.StringIO()
                # The checkout has no hermes/config.yaml from the start, and the
                # home is disposable: a failure here must not write anywhere.
                with (
                    mock.patch.dict(
                        os.environ,
                        {"HERMES_HOME": str(home), "REVIEW_AGENT_MODEL": TEST_MODEL},
                        clear=True,
                    ),
                    mock.patch.object(
                        contract, "source_checkout", return_value=checkout
                    ),
                    mock.patch.object(sys, "argv", ["install.py", *arguments]),
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(stderr),
                    self.assertRaises(SystemExit) as stopped,
                ):
                    load_installer().main()
                self.assertEqual(code, stopped.exception.code)
                self.assertFalse(home.exists())
        self.assertIn(
            f"managed reviewer config.yaml is not in {checkout / 'hermes'}",
            stderr.getvalue(),
        )

    def test_installer_rejects_missing_review_skill_before_writing_home(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            profiles = root / "profiles"
            selected = profiles / "default-standard"
            shutil.copytree(PROFILE_SOURCE, selected)
            (selected / "profile.json").write_text(
                json.dumps({"schema_version": 1, "skills": ["review-agent-docs"]}),
                encoding="utf-8",
            )
            hermes_home = root / "hermes-home"

            with self.assertRaises(SystemExit) as raised:
                self.run_installer(
                    hermes_home,
                    profiles_source=profiles,
                )

            self.assertEqual(2, raised.exception.code)
            self.assertFalse(hermes_home.exists())

    def test_explicit_profile_recovers_from_an_invalid_installed_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            hermes_home = Path(temp) / "hermes-home"
            hermes_home.mkdir()
            (hermes_home / ".review-agent-profile.json").write_text(
                '{"profile": "truncated"}', encoding="utf-8"
            )

            completed = self.run_installer(
                hermes_home,
                "--profile",
                "default-standard",
                profile_environment=None,
            )

            self.assertEqual(0, completed)
            receipt = json.loads(
                (hermes_home / ".review-agent-profile.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual("default-standard", receipt["contract"]["profile"])


if __name__ == "__main__":
    unittest.main()
