import json
import socket
from hashlib import sha256

import pytest

from jupiter_bot.training import DEV_FOLDS, DEV_START, Training, demoBars, readDevelopment, splitFold, trainingSamples
from vault.binance_research import SOURCE, SPOT_COLUMNS, spotKline
from vault.verify_hourly_bars import AVAILABILITY_DELAY, HOUR, canonical_bytes


@pytest.fixture(autouse=True)
def blockNetwork(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("training must run offline")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)


def testTrainingPurgesLabelsAtFoldBoundaries():
    rows, _, folds = demoBars()
    samples = trainingSamples(list(rows.values()))
    start, end = folds[0]
    train, test = splitFold(samples, start, end)
    overlapping = [sample for sample in samples if sample.signalAt < start <= sample.labelAt]

    assert train and test and overlapping
    assert all(sample.labelAt < start for sample in train)
    assert all(start <= sample.signalAt < sample.labelAt < end for sample in test)
    assert not any(sample in train or sample in test for sample in overlapping)


def testTrainingDemoFitsAndDoesNotSaveAModel(tmp_path):
    directory = tmp_path / "models"
    training = Training(directory)

    result = training.run(None)

    assert result["state"] == "complete"
    assert result["report"]["synthetic"] is True
    assert len(result["report"]["folds"]) == 3
    assert all(0 <= fold["accuracy"] <= 1 for fold in result["report"]["folds"])
    assert result == training.run(None)
    assert result["artifact"] is None
    assert not directory.exists()


def testTrainingCsvSavesCandidateButRejectsHoldoutRows(tmp_path):
    demoRows, _, _ = demoBars()
    market = [row[3:] for row in demoRows.values()]
    hours = (DEV_FOLDS[-1][1] - DEV_START) // HOUR
    rows = []
    for index in range(hours + 1):
        utc = DEV_START + index * HOUR
        end = utc + HOUR
        rows.append((utc, end, end + AVAILABILITY_DELAY, *market[index % len(market)]))
    training = Training(tmp_path)
    with pytest.raises(ValueError, match="outside the requested UTC window"):
        training.run(canonical_bytes(rows))
    assert list(tmp_path.iterdir()) == []

    csv = canonical_bytes(rows[:-1])
    result = training.run(csv)
    candidate = json.loads((tmp_path / result["artifact"]).read_text(encoding="utf-8"))

    assert len(list(tmp_path.iterdir())) == 1
    assert candidate["report"]["synthetic"] is False
    assert candidate["report"]["sourceSha256"] == sha256(csv).hexdigest()
    assert candidate["report"]["coverage"]["usable_hours"] == hours
    assert len(candidate["model"]["coefficients"]) == len(candidate["report"]["features"])


def testRejectedDatasetLeavesNoArtifact(tmp_path):
    training = Training(tmp_path)
    with pytest.raises(ValueError, match="header does not match"):
        training.run(b"invalid dataset")
    assert training.result["state"] == "error"
    assert list(tmp_path.iterdir()) == []


def testBinanceImportUsesSpotVolumesAndKeepsTheHoldoutOut():
    utc = int(DEV_START.timestamp()) * 1_000_000
    raw = [str(utc), "80", "82", "79", "81", "20.5", str(utc + 3_600_000_000 - 1),
           "1640.00000010", "20", "12", "960", "0"]
    row = spotKline(raw)
    encoded = "\n".join((",".join(SPOT_COLUMNS), ",".join(row))) + "\n"
    bars, source = readDevelopment(encoded.encode(), DEV_START, DEV_START + HOUR)

    assert source == SOURCE
    assert bars[DEV_START][2] == DEV_START + HOUR + AVAILABILITY_DELAY
    assert bars[DEV_START][3:8] == (20, None, 0, 20_500_000_000, 1_640_000_000)
    assert bars[DEV_START][8] == 80
    assert spotKline(raw, start=DEV_START - HOUR, end=DEV_START) is None
