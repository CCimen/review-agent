from __future__ import annotations

import sys
import unittest
from pathlib import Path

import yaml

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

from review_agent.domain import review as review_domain


class ReviewPartPlanTests(unittest.TestCase):
    def test_the_managed_config_compacts_at_its_threshold_of_the_window(self) -> None:
        # The planner passes the same global threshold to the Hermes compressor.
        # Per-model overrides or absolute caps would also have to be passed.
        config = yaml.safe_load(
            (PACKAGE_ROOT.parent / "hermes" / "config.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(set(config["compression"]), {"threshold", "codex_gpt55_autoraise"})
        self.assertFalse(config["compression"]["codex_gpt55_autoraise"])
        self.assertNotIn("context_length", config["model"])

    def test_part_sizes_follow_the_session_window(self) -> None:
        # At 500K tokens the preferred part matches the measured ~390K-character
        # parts; the largest stays below the 80% compaction point.
        self.assertEqual(
            review_domain.part_sizes(context_tokens=500_000, compaction_tokens=400_000),
            (371_653, 607_874),
        )
        # A smaller window gets proportionally smaller parts instead of compacting.
        self.assertEqual(
            review_domain.part_sizes(context_tokens=272_000, compaction_tokens=217_600),
            (192_125, 320_629),
        )
        # The preferred part never exceeds the largest, even with an early threshold.
        target, limit = review_domain.part_sizes(
            context_tokens=272_000, compaction_tokens=100_000
        )
        self.assertEqual(target, limit)

    def test_a_pull_request_one_session_can_read_is_not_split(self) -> None:
        files = [(f"src/file{index:02}.py", 1_000) for index in range(50)]

        plan = review_domain.plan_review_parts(
            files, part_target=40_000, part_limit=60_000, max_parts=8
        )

        self.assertEqual(plan.parts, ())
        self.assertEqual(plan.unassigned, ())

    def test_a_large_pull_request_is_split_in_path_order_within_the_part_limit(self) -> None:
        sizes = {
            f"{directory}/file{index:02}.py": 10_000
            for directory in ("web", "api", "docs")
            for index in range(10)
        }

        plan = review_domain.plan_review_parts(
            sizes.items(), part_target=80_000, part_limit=120_000, max_parts=8
        )

        self.assertEqual(len(plan.parts), 4)
        self.assertEqual(
            [path for part in plan.parts for path in part], sorted(sizes)
        )
        self.assertTrue(
            all(sum(sizes[path] for path in part) <= 120_000 for part in plan.parts)
        )
        self.assertEqual(plan.unassigned, ())

    def test_import_moves_keep_local_links_and_respect_part_budgets(self) -> None:
        sizes = {"pkg/a.py": 2, "pkg/b.py": 7, "pkg/c.py": 5, "pkg/d.py": 3}
        hints = {path: () for path in sizes}

        def plan(*, local: bool = False, overhead: int = 0) -> tuple[tuple[str, ...], ...]:
            return review_domain.plan_review_parts(
                reversed(sizes.items()), part_target=10, part_limit=12,
                imports={**hints, "pkg/c.py": (".a",), "pkg/b.py": (".a",) if local else ()},
                overhead={"pkg/d.py": overhead},
            ).parts

        original = (("pkg/a.py", "pkg/b.py"), ("pkg/c.py", "pkg/d.py"))
        self.assertEqual(plan(), (("pkg/b.py",), ("pkg/a.py", "pkg/c.py", "pkg/d.py")))
        self.assertEqual(plan(local=True), original)
        self.assertEqual(plan(overhead=1), original)

    def test_files_beyond_the_part_cap_stay_unassigned(self) -> None:
        paths = [f"src/file{index:03}.py" for index in range(100)]

        plan = review_domain.plan_review_parts(
            ((path, 10_000) for path in paths),
            part_target=80_000,
            part_limit=100_000,
            max_parts=4,
        )

        self.assertEqual([len(part) for part in plan.parts], [10, 10, 10, 10])
        self.assertEqual(plan.unassigned, tuple(paths[40:]))

    def test_overflow_keeps_late_migrations_and_deployment_changes_within_budget(self) -> None:
        files = [
            ("a.py", 10), ("b.py", 10), ("compose.yaml", 2),
            ("db/alembic/expand.sql", 4), ("db/migrations/revert.sql", 4),
            ("db/migrations/too-large.sql", 11),
        ]

        plan = review_domain.plan_review_parts(
            reversed(files), part_target=8, part_limit=10, max_parts=2
        )

        self.assertEqual(
            plan.parts,
            (("compose.yaml", "db/alembic/expand.sql", "db/migrations/revert.sql"), ("a.py",)),
        )
        self.assertEqual(plan.unassigned, ("b.py", "db/migrations/too-large.sql"))

    def test_overflow_prioritizes_deployment_at_equal_file_count(self) -> None:
        plan = review_domain.plan_review_parts(
            [("a.py", 10), ("b.py", 10), ("compose.yaml", 10)],
            part_target=8, part_limit=10, max_parts=2,
        )
        self.assertEqual(plan.parts, (("compose.yaml",), ("a.py",)))
        self.assertEqual(plan.unassigned, ("b.py",))

    def test_a_large_migration_cannot_displace_a_part_of_smaller_files(self) -> None:
        files = [("a.py", 10), ("b.py", 5), ("c.py", 5), ("migration.sql", 10)]

        plan = review_domain.plan_review_parts(
            files, part_target=8, part_limit=10, max_parts=2
        )

        self.assertEqual(plan.parts, (("a.py",), ("b.py", "c.py")))
        self.assertEqual(plan.unassigned, ("migration.sql",))

    def test_overflow_keeps_neighbours_if_no_more_migrations_can_fit(self) -> None:
        files = [
            (f"{directory}/{name}", size)
            for directory in "abc"
            for name, size in (("migration.sql", 9), ("reader.py", 1))
        ]

        plan = review_domain.plan_review_parts(
            files, part_target=8, part_limit=10, max_parts=2
        )

        self.assertEqual(
            plan.parts,
            (("a/migration.sql", "a/reader.py"), ("b/migration.sql", "b/reader.py")),
        )
        self.assertEqual(plan.unassigned, ("c/migration.sql", "c/reader.py"))

    def test_more_priority_files_cannot_displace_a_migration_that_fit_a_gap(self) -> None:
        plan = review_domain.plan_review_parts(
            [("a.py", 16_000), ("b/migration.sql", 8_000), ("c/migration.sql", 16_000),
             ("d/migration.sql", 8_000), ("e/migration.sql", 2_000)],
            part_target=15_000, part_limit=20_000, max_parts=1,
        )
        # Prioritizing b and d loses e even though it raises the migration count.
        self.assertEqual(plan.parts, (("a.py", "e/migration.sql"),))

    def test_a_shorter_migration_first_plan_must_catch_up_after_filling_gaps(self) -> None:
        tail = [
            ("b.py", 10_000), ("c.py", 5_000), ("d.py", 20_000), ("e.py", 2_000),
            ("migrations/1.sql", 20_000), ("migrations/2.sql", 2_000),
        ]

        def plan(*first: tuple[str, int]) -> review_domain.ReviewPartPlan:
            return review_domain.plan_review_parts(
                reversed([*first, *tail]), part_target=15_000, part_limit=20_000, max_parts=2
            )

        # Both plans fit four files after filling gaps. Keep both migrations.
        equal = plan(("a.py", 20_000))
        self.assertEqual(
            equal.parts, (("migrations/1.sql",), ("migrations/2.sql", "b.py", "c.py"))
        )
        self.assertEqual(equal.unassigned, ("a.py", "d.py", "e.py"))

        # At the same size, two smaller files make path order cover five.
        shorter = plan(("a.py", 10_000), ("aa.py", 10_000))
        self.assertEqual(
            shorter.parts, (("a.py", "aa.py"), ("b.py", "c.py", "migrations/2.sql"))
        )
        self.assertEqual(shorter.unassigned, ("d.py", "e.py", "migrations/1.sql"))

    def test_path_order_can_fit_both_migrations_and_an_extra_file_after_filling(self) -> None:
        plan = review_domain.plan_review_parts(
            [("a.py", 13_000), ("b/migration.sql", 9_000),
             ("c.py", 9_000), ("d/migration.sql", 5_000)],
            part_target=15_000, part_limit=20_000, max_parts=2,
        )

        # Packing migrations first leaves c.py out. The last migration fits beside a.py.
        self.assertEqual(
            plan.parts, (("a.py", "d/migration.sql"), ("b/migration.sql", "c.py"))
        )
        self.assertEqual(plan.unassigned, ())

    def test_an_extra_migration_cannot_reduce_total_coverage_after_filling(self) -> None:
        plan = review_domain.plan_review_parts(
            [("a.py", 11_000), ("b/migration.sql", 20_000),
             ("c.py", 7_000), ("d/migration.sql", 20_000)],
            part_target=15_000, part_limit=20_000, max_parts=2,
        )

        # Both prefixes fit two files. Only path order leaves room for c.py.
        self.assertEqual(plan.unassigned, ("d/migration.sql",))

    def test_a_tie_after_filling_keeps_the_migrations_in_the_path_order_plan(self) -> None:
        plan = review_domain.plan_review_parts(
            [("a/migration.sql", 14_000), ("b/migration.sql", 10_000), ("c.py", 11_000),
             ("d/migration.sql", 10_000), ("e/migration.sql", 7_000)],
            part_target=15_000, part_limit=20_000, max_parts=2,
        )

        # Both plans fit three migrations. Keep e, which filled the gap beside b.
        self.assertEqual(plan.unassigned, ("c.py", "d/migration.sql"))

    def test_fitting_more_files_cannot_cost_a_migration_after_filling(self) -> None:
        files = [
            ("a/migration.sql", 12_000), ("b/migration.sql", 9_000), ("c.py", 12_000),
            ("d/migration.sql", 5_000), ("e/migration.sql", 8_500), ("f.py", 5_000),
            ("g/migration.sql", 20_000),
        ]

        def missing(*extra: tuple[str, int]) -> tuple[str, ...]:
            return review_domain.plan_review_parts(
                [*files, *extra], part_target=15_000, part_limit=20_000, max_parts=2
            ).unassigned

        # Only path order covers e. Keep it both on a tie and when putting
        # migrations first fits another file beside b and d.
        self.assertEqual(missing(), ("c.py", "f.py", "g/migration.sql"))
        self.assertEqual(missing(("ff.py", 3_000)), ("c.py", "f.py", "ff.py", "g/migration.sql"))

    def test_a_priority_tie_before_filling_can_still_gain_a_migration(self) -> None:
        plan = review_domain.plan_review_parts(
            [("a.py", 5_000), ("migrations/1.sql", 10_000),
             ("migrations/2.sql", 11_000), ("migrations/3.sql", 6_000)],
            part_target=15_000, part_limit=20_000, max_parts=1,
        )
        self.assertEqual(plan.parts, (("migrations/1.sql", "migrations/3.sql"),))

    def test_catching_up_cannot_trade_away_a_migration_that_fit_a_gap(self) -> None:
        files = [
            ("a.py", 12_000), ("ab.py", 100), ("ac.py", 100),
            ("b.py", 14_000), ("bb.py", 100),
            ("migrations/1.sql", 10_000), ("migrations/2.sql", 6_500),
            ("migrations/3.sql", 10_000), ("migrations/4.sql", 6_500),
            ("migrations/5.sql", 4_000),
        ]

        plan = review_domain.plan_review_parts(
            files, part_target=15_000, part_limit=20_000, max_parts=2
        )

        # The alternative fits seven files, but loses the fifth migration.
        self.assertEqual(
            plan.parts, (("a.py", "ab.py", "ac.py", "migrations/5.sql"), ("b.py", "bb.py"))
        )

        # Without the fifth migration, the seven-file plan is a strict gain.
        more = review_domain.plan_review_parts(
            files[:-1], part_target=15_000, part_limit=20_000, max_parts=2
        )
        self.assertEqual(more.unassigned, ("a.py", "b.py"))

    def test_gap_filling_reserves_room_for_path_metadata(self) -> None:
        long_path = "d/" + "x" * 495 + ".py"
        quoted_path = "e/" + 'say"' * 20 + ".py"
        files = [
            ("a.py", 18_000), ("b.py", 20_000), ("c.py", 20_000),
            (long_path, 18), (quoted_path, 18), ("z.py", 200),
        ]

        plan = review_domain.plan_review_parts(
            files, part_target=15_000, part_limit=20_000, max_parts=2
        )

        self.assertEqual(plan.parts, (("a.py", "z.py"), ("b.py",)))
        self.assertEqual(plan.unassigned, ("c.py", long_path, quoted_path))

    def test_whole_file_packing_does_not_leave_a_readable_file_unassigned(self) -> None:
        plan = review_domain.plan_review_parts(
            [("a.py", 6), ("b.py", 6), ("c.py", 6)],
            part_target=10,
            part_limit=17,
            max_parts=2,
        )

        self.assertEqual(plan.parts, (("a.py", "b.py"), ("c.py",)))
        self.assertEqual(plan.unassigned, ())

    def test_a_file_no_session_can_read_is_left_unassigned(self) -> None:
        files = [("db/dump.sql", 70)] + [(f"src/file{index:02}.py", 5) for index in range(20)]

        plan = review_domain.plan_review_parts(
            files, part_target=40, part_limit=60, max_parts=8
        )

        self.assertEqual([len(part) for part in plan.parts], [8, 8, 4])
        self.assertEqual(plan.unassigned, ("db/dump.sql",))

    def test_readable_files_that_fit_one_session_are_not_split_around_a_huge_file(self) -> None:
        # The single session then reads the huge file as far as it gets, which
        # covers more than a split review that excludes it.
        plan = review_domain.plan_review_parts(
            [("db/dump.sql", 70), ("src/a.py", 5), ("src/b.py", 5)],
            part_target=40,
            part_limit=60,
            max_parts=8,
            overhead={"src/a.py": 35, "src/b.py": 35},
        )

        self.assertEqual(plan.parts, ())
        self.assertEqual(plan.unassigned, ())

    def test_overhead_balances_parts_without_displacing_a_patch_that_fits(self) -> None:
        files = [("a", 1), ("b", 1), ("c", 1), ("d", 1)]
        plan = review_domain.plan_review_parts(
            files, part_target=40, part_limit=60, max_parts=2,
            overhead={"a": 59, "b": 50, "c": 50, "d": 50},
        )
        self.assertEqual(plan.parts, (("a", "b"), ("c", "d")))
        self.assertEqual(plan.unassigned, ())

    def test_one_large_patch_does_not_raise_the_target_for_other_parts(self) -> None:
        plan = review_domain.plan_review_parts(
            [("a", 60), ("b", 20), ("c", 20), ("d", 20)],
            part_target=40, part_limit=60,
        )
        self.assertEqual(plan.parts, (("a",), ("b", "c"), ("d",)))

    def test_a_relaxed_estimate_still_limits_patch_text(self) -> None:
        plan = review_domain.plan_review_parts(
            [("a", 40), ("b", 30), ("c", 30)],
            part_target=40, part_limit=60, max_parts=2, overhead={"c": 60},
        )
        self.assertEqual(plan.parts, (("a",), ("b", "c")))

    def test_a_missing_patch_is_sized_from_its_changed_lines(self) -> None:
        self.assertEqual(review_domain.changed_file_diff_size(patch_chars=3, changes=9), 3)
        self.assertEqual(
            review_domain.changed_file_diff_size(patch_chars=0, changes=100),
            100 * review_domain.MISSING_PATCH_CHARS_PER_LINE,
        )
        self.assertEqual(review_domain.changed_file_diff_size(patch_chars=0, changes=0), 1)


if __name__ == "__main__":
    unittest.main()
