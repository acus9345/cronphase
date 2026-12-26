import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from cronphase.parser import CronExpression, parse_manifest
from cronphase.engine import simulate_day
from cronphase.solver import SolverConfig, optimize_fleet
from cronphase.diff import apply_rewrites, generate_unified_diff
from cronphase.cli import main as cli_main


class TestCronPhase(unittest.TestCase):
    def test_cron_expression_parsing_and_macros(self):
        c1 = CronExpression.parse("*/15 * * * *")
        self.assertEqual(c1.minutes, (0, 15, 30, 45))
        self.assertEqual(len(c1.firing_minutes_in_day()), 4 * 24)

        c2 = CronExpression.parse("@midnight")
        self.assertEqual(c2.minutes, (0,))
        self.assertEqual(c2.hours, (0,))
        self.assertEqual(c2.firing_minutes_in_day(), [0])

        c3 = CronExpression.parse("7-59/15 * * * *")
        self.assertEqual(c3.minutes, (7, 22, 37, 52))

    def test_dom_dow_or_semantics(self):
        c = CronExpression.parse("0 0 15 * 1")  # 15th of month OR Monday
        self.assertTrue(c.matches_minute_of_day(0, day_of_week=1, day_of_month=2))
        self.assertTrue(c.matches_minute_of_day(0, day_of_week=3, day_of_month=15))
        self.assertFalse(c.matches_minute_of_day(0, day_of_week=3, day_of_month=2))

    def test_midnight_spillover_simulation(self):
        manifest = "55 23 * * * /bin/backup.sh # @name=late-job @duration=10m @weight=5.0\n"
        jobs = parse_manifest(manifest)
        sim = simulate_day(jobs)
        self.assertEqual(sim.timeline[1435].concurrency, 1)
        self.assertEqual(sim.timeline[0].concurrency, 1)
        self.assertEqual(sim.timeline[4].concurrency, 1)
        self.assertEqual(sim.timeline[5].concurrency, 0)

    def test_phase_shift_solver_reduces_peak_and_preserves_frequency(self):
        raw = """
        */15 * * * * /bin/job_a.sh # @name=job-a @duration=3m @weight=5.0
        */15 * * * * /bin/job_b.sh # @name=job-b @duration=3m @weight=5.0
        */15 * * * * /bin/job_c.sh # @name=job-c @duration=3m @weight=5.0
        0 * * * * /bin/job_d.sh # @name=job-d @duration=4m @weight=6.0 @lock
        0 * * * * /bin/job_e.sh # @name=job-e @duration=4m @weight=6.0
        """
        jobs = parse_manifest(raw)
        opt_jobs, rewrites, before_sim, after_sim = optimize_fleet(jobs, SolverConfig(strategy="anneal"))

        self.assertAlmostEqual(before_sim.peak_load, 27.0)
        self.assertLess(after_sim.peak_load, before_sim.peak_load)
        self.assertLessEqual(after_sim.peak_concurrency, 2)

        job_d_after = [j for j in opt_jobs if j.name == "job-d"][0]
        self.assertEqual(job_d_after.cron.format_canonical(), "0 * * * *")

        for orig, opt in zip(jobs, opt_jobs):
            self.assertEqual(
                len(orig.cron.firing_minutes_in_day()),
                len(opt.cron.firing_minutes_in_day()),
            )

        rewritten = apply_rewrites(raw, jobs, rewrites)
        diff_txt = generate_unified_diff(raw, rewritten, "crontab")
        self.assertIn("--- a/crontab", diff_txt)
        self.assertIn("+++ b/crontab", diff_txt)

    def test_multi_hour_lattice_shifting(self):
        raw = """
        0 */4 * * * /bin/sync_a.sh # @name=sync-a @duration=10m @weight=7.0
        0 */4 * * * /bin/sync_b.sh # @name=sync-b @duration=10m @weight=7.0
        """
        jobs = parse_manifest(raw)
        opt_jobs, _, before_sim, after_sim = optimize_fleet(jobs)
        self.assertAlmostEqual(before_sim.peak_load, 14.0)
        self.assertAlmostEqual(after_sim.peak_load, 7.0)
        for orig, opt in zip(jobs, opt_jobs):
            self.assertEqual(len(orig.cron.firing_minutes_in_day()), len(opt.cron.firing_minutes_in_day()))

    def test_yaml_parsing_and_strategies(self):
        yaml_txt = """
apiVersion: batch/v1
kind: CronJob
metadata:
  name: k8s-rollup-a
spec:
  schedule: "*/10 * * * *" # @duration=2m @weight=4.0
---
apiVersion: batch/v1
kind: CronJob
metadata:
  name: k8s-rollup-b
spec:
  schedule: "*/10 * * * *" # @duration=2m @weight=4.0
"""
        jobs = parse_manifest(yaml_txt)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0].name, "k8s-rollup-a")
        self.assertEqual(jobs[0].source_format, "k8s")

        for strat in ("fnv-hash", "prime-splay", "anneal"):
            _, _, b_sim, a_sim = optimize_fleet(jobs, SolverConfig(strategy=strat))
            self.assertLessEqual(a_sim.peak_load, b_sim.peak_load)

    def test_dow_7_matches_sunday(self):
        c = CronExpression.parse("0 0 * * sun")
        self.assertTrue(c.matches_minute_of_day(0, day_of_week=0))
        self.assertTrue(c.matches_minute_of_day(0, day_of_week=7))
        self.assertFalse(c.matches_minute_of_day(0, day_of_week=1))

    def test_single_hour_and_multi_hour_window_constraints(self):
        # Single-hour window must move daily job into hour 2 across all strategies
        for strat in ("anneal", "fnv-hash", "prime-splay"):
            jobs = parse_manifest("0 0 * * * /bin/a.sh # @window=02-02\n")
            opt, _, _, _ = optimize_fleet(jobs, SolverConfig(strategy=strat))
            self.assertEqual(opt[0].cron.hours, (2,))

        # Multi-hour */12 job with @window=02-16 must stay within hours 2..16
        for strat in ("anneal", "fnv-hash", "prime-splay"):
            jobs = parse_manifest(
                "0 */12 * * * /bin/a.sh # @name=a @window=02-16\n"
                "0 */12 * * * /bin/b.sh # @name=b @window=02-16\n"
            )
            opt, _, _, _ = optimize_fleet(jobs, SolverConfig(strategy=strat))
            for j in opt:
                self.assertTrue(all(2 <= h <= 16 for h in j.cron.hours), (strat, j.cron.hours))

        # Multi-hour */4 job cannot fit in 01-05, so hour field must not be shifted outside
        jobs = parse_manifest("0 */4 * * * /bin/a.sh # @window=01-05\n")
        opt, _, _, _ = optimize_fleet(jobs, SolverConfig(strategy="anneal"))
        self.assertEqual(opt[0].cron.hours, (0, 4, 8, 12, 16, 20))

    def test_window_24_hour_end_parsing(self):
        jobs = parse_manifest(
            "0 0 * * * /bin/a.sh # @window=00:00-24:00\n"
            "0 18 * * * /bin/b.sh # @window=18:00-24:00\n"
        )
        self.assertEqual((jobs[0].window_start_hour, jobs[0].window_end_hour), (0, 23))
        self.assertEqual((jobs[1].window_start_hour, jobs[1].window_end_hour), (18, 23))

    def test_no_noop_format_only_rewrites(self):
        jobs = parse_manifest("01 03 * * * /bin/a.sh\n")
        opt, rw, _, _ = optimize_fleet(jobs, SolverConfig(strategy="anneal", preserve_hours_for_daily=True))
        self.assertEqual(rw, [])
        self.assertEqual(opt[0].cron.raw, "01 03 * * *")

    def test_crontab_comment_isolation_and_tab_comments(self):
        raw = (
            "# Set PATH for jobs\n"
            "PATH=/usr/local/bin:/usr/bin\n"
            "0 0 * * * /bin/actual.sh\t# @name=actual-job @duration=5m\n"
        )
        jobs = parse_manifest(raw)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].name, "actual-job")
        self.assertEqual(jobs[0].duration_min, 5)
        opt, rw, _, _ = optimize_fleet(jobs)
        if rw:
            rewritten = apply_rewrites(raw, jobs, rw)
            self.assertIn("\t# @name=actual-job @duration=5m", rewritten)

    def test_yaml_metadata_clamping_and_github_actions(self):
        gh_yaml = """
name: Nightly Audit
on:
  schedule:
    - cron: '0 * * * *' # @duration=999m @weight=0.01
    - cron: '0 * * * *' # @duration=4m @weight=5.0
"""
        jobs = parse_manifest(gh_yaml)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0].source_format, "github")
        self.assertEqual(jobs[0].name, "Nightly Audit")
        self.assertEqual(jobs[0].duration_min, 180)
        self.assertEqual(jobs[0].weight, 0.5)

    def test_cli_path_diff_header_and_error_handling(self):
        buf = io.StringIO()
        manifest_path = os.path.join("examples", "prod.crontab")
        with contextlib.redirect_stdout(buf):
            rc = cli_main([manifest_path, "--optimize", "--diff"])
        self.assertEqual(rc, 0)
        self.assertIn("--- a/prod.crontab", buf.getvalue())
        self.assertIn("+++ b/prod.crontab", buf.getvalue())

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc_missing = cli_main(["does-not-exist-cronphase.crontab"])
        self.assertEqual(rc_missing, 1)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_gate = cli_main(["examples/prod.crontab", "--max-crest-factor", "2.5"])
        self.assertEqual(rc_gate, 2)

    def test_subhourly_and_nonperiodic_window_constraints(self):
        for strat in ("anneal", "fnv-hash", "prime-splay"):
            jobs = parse_manifest(
                "*/15 0 * * * /bin/a.sh # @name=a @window=02-04\n"
                "0,30 */12 * * * /bin/b.sh # @name=b @window=02-16\n"
                "5,20 0 * * * /bin/c.sh # @name=c @window=02-04\n"
            )
            opt, rw, _, _ = optimize_fleet(jobs, SolverConfig(strategy=strat))
            self.assertTrue(all(2 <= h <= 4 for h in opt[0].cron.hours), (strat, opt[0].cron.hours))
            self.assertEqual(len(opt[0].cron.firing_minutes_in_day()), 4)
            self.assertTrue(all(2 <= h <= 16 for h in opt[1].cron.hours), (strat, opt[1].cron.hours))
            self.assertEqual(len(opt[1].cron.firing_minutes_in_day()), 4)
            self.assertTrue(all(2 <= h <= 4 for h in opt[2].cron.hours), (strat, opt[2].cron.hours))
            self.assertEqual(opt[2].cron.minutes, (5, 20))
            rw_ids = {r.job_id for r in rw}
            for orig, new in zip(jobs, opt):
                if orig.id not in rw_ids:
                    self.assertEqual(new.cron.raw, orig.cron.raw)

    def test_window_with_times_ends_at_the_given_time(self):
        def window(text):
            job = parse_manifest(f"0 1 * * * /bin/a.sh # @window={text}\n")[0]
            return job.window_start_hour, job.window_end_hour

        self.assertEqual(window("00:00-04:00"), (0, 3))
        self.assertEqual(window("01:30-05:15"), (2, 4))
        self.assertEqual(window("22:00-02:00"), (22, 1))
        self.assertEqual(window("02:15-02:45"), (2, 2))
        self.assertEqual(window("00-04"), (0, 4))

    def test_window_across_midnight_keeps_the_night_of_fixed_days(self):
        for strat in ("anneal", "fnv-hash", "prime-splay"):
            for hour, expected in ((23, {22, 23}), (1, {0, 1, 2})):
                raw = "".join(f"0 {hour} * * 1 /bin/{i}.sh # @window=22-02 @duration=50m\n" for i in range(8))
                opt, _, _, _ = optimize_fleet(parse_manifest(raw), SolverConfig(strategy=strat))
                self.assertLessEqual({j.cron.hours[0] for j in opt}, expected, (strat, hour))

    def test_duration_units(self):
        for text, minutes in (("1h", 60), ("90s", 2), ("1h30m", 90), ("2.5m", 3), ("8", 8), ("15min", 15)):
            job = parse_manifest(f"0 0 * * * /bin/a.sh # @duration={text}\n")[0]
            self.assertEqual(job.duration_min, minutes, text)

    def test_diff_output_applies_with_git(self):
        jobs = "0 * * * * /bin/a.sh\n0 * * * * /bin/b.sh"
        cases = {
            "lf": f"{jobs}\n",
            "crlf": f"{jobs}\n".replace("\n", "\r\n"),
            "no-final-newline": jobs,
            "blank-lines-at-end": f"{jobs}\n\n\n",
            "non-ascii": f"# caf\u00e9 \u65e5\u672c \u2014\n{jobs}\n",
        }
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name, text in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "jobs.crontab")
                with open(path, "wb") as f:
                    f.write(text.encode("utf-8"))
                result = subprocess.run(
                    [sys.executable, "-m", "cronphase", path, "--diff"], cwd=root, capture_output=True
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                applied = subprocess.run(
                    ["git", "-c", "core.autocrlf=false", "apply", "-"], cwd=tmp, input=result.stdout, capture_output=True
                )
                self.assertEqual(applied.returncode, 0, applied.stderr)
                with open(path, "rb") as f:
                    changed = f.read().decode("utf-8")
                self.assertNotEqual(changed, text)
                self.assertEqual(changed.split("/bin/b.sh")[1], text.split("/bin/b.sh")[1])

    def test_derive_job_name_strips_full_annotations(self):
        jobs = parse_manifest(
            "0 0 * * * /usr/local/bin/db_sync.sh # @weight=4.5 @window=00:00-04:00\n"
            "0 1 * * * /usr/local/bin/db_sync.sh # Nightly DB sync @weight=4.5 @window=00:00-04:00\n"
        )
        self.assertEqual(jobs[0].name, "db_sync")
        self.assertEqual(jobs[1].name, "nightly-db-sync")

    def test_yaml_k8s_classification_invalid_isolation_and_names(self):
        k8s_yaml = """
apiVersion: batch/v1
kind: CronJob
metadata:
  name: broken-template-job
spec:
  # @duration=99m
  schedule: "{{ .Values.schedule }}"
apiVersion: batch/v1
kind: CronJob
metadata:
  name: first-k8s-job
spec:
  schedule: "*/15 * * * *" # cron: syncs orders
apiVersion: batch/v1
kind: CronJob
metadata:
  name: second-k8s-job
spec:
  schedule: "*/15 * * * *"
"""
        jobs = parse_manifest(k8s_yaml)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0].source_format, "k8s")
        self.assertEqual(jobs[0].name, "first-k8s-job")
        self.assertNotEqual(jobs[0].duration_min, 99)
        self.assertEqual(jobs[1].source_format, "k8s")
        self.assertEqual(jobs[1].name, "second-k8s-job")

        gh_yaml = """
name: "CI / Nightly (Prod)"
on:
  schedule:
    - cron: '0 * * * *'
"""
        gh_jobs = parse_manifest(gh_yaml)
        self.assertEqual(len(gh_jobs), 1)
        self.assertEqual(gh_jobs[0].source_format, "github")
        self.assertEqual(gh_jobs[0].name, "CI / Nightly (Prod)")

    def test_cli_cp1252_sparkline_fallback_and_decode_error(self):

        raw_bytes = io.BytesIO()
        wrapper = io.TextIOWrapper(raw_bytes, encoding="cp1252")
        with contextlib.redirect_stdout(wrapper):
            rc = cli_main(["examples/prod.crontab", "--optimize"])
        wrapper.flush()
        self.assertEqual(rc, 0)
        text = raw_bytes.getvalue().decode("cp1252")
        self.assertIn("WAVEFORM   | [", text)
        self.assertIn("DE-PHASED  | [", text)

        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tf.write(b"\xff\xfe\x00\x81")
            bad_path = tf.name
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc_bad = cli_main([bad_path])
            self.assertEqual(rc_bad, 1)
        finally:
            os.unlink(bad_path)


if __name__ == "__main__":
    unittest.main()
