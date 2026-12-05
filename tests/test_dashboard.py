from threading import Event
from types import SimpleNamespace

import pytest

from jupiter_bot import __main__ as cli
from jupiter_bot.dashboard import readDashboard
from jupiter_bot.ledger import Ledger, paperWriter
from jupiter_bot.paper_controls import EDITABLE, PaperControls
from jupiter_bot.trading import Config


def testDashboardReadsReplayWithoutChangingLedger(tmp_path):
    dbPath = tmp_path / "replay.sqlite"
    cli.run(SimpleNamespace(
        command="replay",
        config=cli.ROOT / "config.example.json",
        fixture=cli.ROOT / "tests/fixtures/momentum.json",
        db=dbPath,
    ))
    original = dbPath.read_bytes()

    snapshot = readDashboard(dbPath)

    assert snapshot["mode"] == "replay"
    assert len(snapshot["events"]) == 6
    assert [event["side"] for event in snapshot["events"] if event["fill"]] == ["buy", "sell"]
    assert snapshot["events"][-1]["equityUsdc"] == "99369197"
    assert snapshot["events"][-1]["solLamports"] == "0"
    assert snapshot["events"][0]["markUsdc"] == "100000000"
    assert dbPath.read_bytes() == original


def testDashboardDoesNotCreateMissingLedger(tmp_path):
    dbPath = tmp_path / "missing.sqlite"
    assert readDashboard(dbPath)["events"] == []
    assert not dbPath.exists()


def testDashboardRejectsUnsupportedLedgerMode(tmp_path):
    dbPath = tmp_path / "unsupported.sqlite"
    Ledger(dbPath, "unsupported:test", 0).close()
    with pytest.raises(ValueError, match="expected a paper or replay ledger"):
        readDashboard(dbPath)


def testPaperControlsSaveStartPauseAndStop(tmp_path):
    example = cli.ROOT / "config.example.json"
    localConfig = tmp_path / "config.local.json"
    base = tmp_path / "paper.sqlite"
    initial = Config.load(example)
    Ledger(base, initial.paperIdentity(), initial.allocationUsdc).close()
    original = base.read_bytes()
    started = Event()

    def runPaper(path, cfg, *, stop, pause):
        assert path != base
        Ledger(path, cfg.paperIdentity(), cfg.allocationUsdc).close()
        started.set()
        stop.wait(timeout=3)

    controls = PaperControls(base, localConfig, example, runPaper)
    settings = controls.settings()["fields"]
    assert set(settings) == set(EDITABLE)
    with pytest.raises(ValueError):
        controls.save({**settings, "liveEnabled": True})
    assert not localConfig.exists()
    settings["intervalSeconds"] = "30"
    controls.save(settings)
    assert Config.load(localConfig).intervalSeconds == 30

    try:
        controls.act("start")
        assert started.wait(timeout=2)
        assert controls.status("paper")["state"] == "running"
        with pytest.raises(ValueError, match="already active"):
            controls.act("start")
        with pytest.raises(ValueError, match="before saving"):
            controls.save(settings)
        assert controls.act("pause")["state"] == "paused"
        assert controls.act("resume")["state"] == "running"
        controls.act("stop")
    finally:
        controls.close()

    assert controls.status("paper")["state"] == "stopped"
    assert controls.dbPath.is_file() and base.read_bytes() == original


def testPaperWriterRefusesSecondWriterAndReleasesOnExit(tmp_path):
    dbPath = tmp_path / "paper.sqlite"
    with paperWriter(dbPath):
        with pytest.raises(ValueError, match="already has a writer"):
            with paperWriter(dbPath):
                pytest.fail("A second writer acquired the paper lock")
    with paperWriter(dbPath):
        assert not dbPath.exists()
