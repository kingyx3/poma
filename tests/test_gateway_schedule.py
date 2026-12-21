from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from ops.scripts import gateway_schedule as schedule

CRON = "*/5 * * * * cd /opt/poma && docker compose run --rm poma monitor"
RECONCILE = "*/2 * * * * cd /opt/poma && docker compose run --rm poma reconcile-orders"
OTHER = "0 1 * * * /usr/bin/true"


class TestSchedule(TestCase):
    def test_pause_across_uid_aliases_preserves_unrelated_cron(self):
        spool = {"ubuntu": [CRON, OTHER], "poma": [RECONCILE]}
        with (
            patch.object(schedule, "aliases", return_value=("ubuntu", ["ubuntu", "poma"])),
            patch.object(schedule, "read_cron", side_effect=lambda user: spool[user]),
            patch.object(schedule, "write_cron", side_effect=lambda user, lines: spool.__setitem__(user, lines)),
        ):
            schedule.pause()
        assert spool == {"ubuntu": [OTHER], "poma": []}

    def test_enable_paper_installs_on_canonical_name(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text("TRADING_MODE=paper\n")
            (root / "ops/cron").mkdir(parents=True)
            (root / "ops/cron/poma.cron").write_text(CRON + "\n" + RECONCILE + "\n")
            spool = {"ubuntu": [OTHER], "poma": [CRON]}
            with (
                patch.object(schedule, "APP_DIR", root),
                patch.object(schedule, "aliases", return_value=("ubuntu", ["ubuntu", "poma"])),
                patch.object(schedule, "read_cron", side_effect=lambda user: spool[user]),
                patch.object(schedule, "write_cron", side_effect=lambda user, lines: spool.__setitem__(user, lines)),
                patch.object(schedule.subprocess, "run"),
            ):
                schedule.enable("paper")
            assert spool == {"ubuntu": [OTHER, CRON, RECONCILE], "poma": []}
