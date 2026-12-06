import csv
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from io import StringIO
from math import log1p
from pathlib import Path
from statistics import pstdev
from tempfile import NamedTemporaryFile
from threading import Lock
from uuid import uuid4

from vault.binance_research import LICENSE, SOURCE as BINANCE_SOURCE, SPOT_COLUMNS, TERMS, readSpotCsv
from vault.run_baselines import PRICE_TICK_SCALE, SCENARIOS, WINDOWS, proxy_quote
from vault.verify_hourly_bars import AVAILABILITY_DELAY, HOUR, audit, read_csv, utc_text, utc_timestamp

from .market import SOL, USDC

MAX_CSV_BYTES = 2 * 1024 * 1024
DEV_START = utc_timestamp("2026-06-01")
DEV_FOLDS = tuple(
    tuple(map(utc_timestamp, dates)) for name, dates in WINDOWS.items() if name.startswith("development-")
)
HOLD_HOURS = 6
LOOKBACK_HOURS = 6
FEATURES = ("solReturn3h", "solReturnVolatility6h", "logUsdcVolume")
SCENARIO = SCENARIOS["base"]
ENTRY_USDC = SCENARIO.policy().entryUsdc


@dataclass(frozen=True)
class Sample:
    signalAt: datetime
    labelAt: datetime
    features: tuple[float, ...]
    target: int


def trainingSamples(rows):
    samples = []
    exitOffset = SCENARIO.delay_bars + HOLD_HOURS
    for index in range(LOOKBACK_HOURS, len(rows) - exitOffset):
        lookback = rows[index - LOOKBACK_HOURS:index + 1]
        future = rows[index + 1:index + exitOffset + 1]
        if any(row[5] or row[8] is None for row in lookback + future):
            continue
        prices = [float(row[8]) for row in lookback]
        returns = [later / earlier - 1 for earlier, later in zip(prices, prices[1:])]
        features = (prices[-1] / prices[-4] - 1, pstdev(returns), log1p(float(lookback[-1][7]) / 1e6))
        entryTicks = int(future[SCENARIO.delay_bars - 1][8] * PRICE_TICK_SCALE)
        exitTicks = int(future[-1][8] * PRICE_TICK_SCALE)
        lamports = proxy_quote("buy", ENTRY_USDC, entryTicks, 0, SCENARIO.adverse_bps).minOut
        proceeds = proxy_quote("sell", lamports, exitTicks, 0, SCENARIO.adverse_bps).minOut
        target = int(lamports > 0 and proceeds > ENTRY_USDC + 2 * SCENARIO.fee_micro_usdc)
        samples.append(Sample(lookback[-1][2], future[-1][2], features, target))
    return samples


def splitFold(samples, start, end):
    train = [sample for sample in samples if sample.labelAt < start]
    test = [sample for sample in samples if start <= sample.signalAt and sample.labelAt < end]
    return train, test


def demoBars():
    start = utc_timestamp("2026-01-01")
    folds = tuple((start + timedelta(days=day), start + timedelta(days=day + 2)) for day in (4, 6, 8))
    rows = {}
    for hour in range(10 * 24):
        at = start + hour * HOUR
        price = Decimal(60 + abs(hour % 24 - 12) + (hour // 24) % 3)
        lamports = 1_000_000_000 + (hour % 4) * 1_000_000_000
        usdc = int(price * lamports / 1_000)
        rows[at] = (at, at + HOUR, at + HOUR + AVAILABILITY_DELAY, 1, 0, 0, lamports, usdc, price)
    return rows, start, folds


def readDevelopment(source, start, end):
    try:
        file = StringIO(source.decode("utf-8-sig"), newline="")
        header = tuple(next(csv.reader(file, strict=True), []))
    except UnicodeDecodeError:
        raise ValueError("The hourly dataset must be a UTF-8 CSV.") from None
    except csv.Error as error:
        raise ValueError(f"Invalid CSV header: {error}") from None
    file.seek(0)
    if header == SPOT_COLUMNS:
        return readSpotCsv(file, start, end), BINANCE_SOURCE
    return read_csv(file, start, end), "jupiter-hourly-schema"


def fitCandidate(source):
    try:
        from sklearn import __version__ as sklearnVersion
        from sklearn.linear_model import LogisticRegression
        from sklearn.metrics import accuracy_score
        from sklearn.pipeline import make_pipeline
        from sklearn.preprocessing import StandardScaler
    except ImportError:
        raise ValueError("Install requirements-dev.txt in the dashboard's Python environment.") from None

    demo = source is None
    if demo:
        rows, start, folds = demoBars()
        datasetSource = "synthetic"
    else:
        start, folds = DEV_START, DEV_FOLDS
        rows, datasetSource = readDevelopment(source, start, folds[-1][1])
    coverage = audit(rows, start, folds[-1][1], for_scoring=True)
    if not coverage["passed"]:
        raise ValueError(
            f"Dataset coverage failed: {coverage['row_count']} of {coverage['expected_hours']} hours present, "
            f"{coverage['usable_hours']} usable, {coverage['conflicting_swap_keys']} conflicting swap keys. "
            "Provide the complete development grid with at least 99% usable hours and no gap longer than two hours."
        )
    samples = trainingSamples([rows[hour] for hour in sorted(rows)])

    def fit(subset):
        targets = [sample.target for sample in subset]
        if len(set(targets)) != 2:
            raise ValueError("A training fold needs both profitable and unprofitable after-cost labels.")
        pipeline = make_pipeline(StandardScaler(), LogisticRegression(C=1, max_iter=500, random_state=0))
        return pipeline.fit([sample.features for sample in subset], targets)

    results = []
    for foldStart, foldEnd in folds:
        train, test = splitFold(samples, foldStart, foldEnd)
        if not test:
            raise ValueError("A development fold has no usable evaluation samples.")
        pipeline = fit(train)
        actual = [sample.target for sample in test]
        predicted = pipeline.predict([sample.features for sample in test])
        majority = int(sum(sample.target for sample in train) * 2 > len(train))
        results.append({
            "startUtc": utc_text(foldStart),
            "endUtc": utc_text(foldEnd),
            "trainRows": len(train),
            "testRows": len(test),
            "accuracy": float(accuracy_score(actual, predicted)),
            "majorityAccuracy": float(accuracy_score(actual, [majority] * len(test))),
        })

    final = [sample for sample in samples if sample.labelAt < folds[-1][1]]
    pipeline = fit(final)
    scaler, estimator = pipeline.named_steps["standardscaler"], pipeline.named_steps["logisticregression"]
    report = {
        "protocol": "sol-usdc-candidate-dev-v1",
        "synthetic": demo,
        "datasetSource": datasetSource,
        "pair": "SOL/USDC",
        "pairMints": None if datasetSource == BINANCE_SOURCE else [SOL, USDC],
        "coverage": coverage,
        "folds": results,
        "finalFitRows": len(final),
        "features": FEATURES,
        "settings": {
            "seed": 0, "regularizationC": 1, "horizonHours": HOLD_HOURS, "lookbackHours": LOOKBACK_HOURS,
            "entryDelayHours": SCENARIO.delay_bars, "adverseBpsPerSide": SCENARIO.adverse_bps,
            "feeMicroUsdcPerSide": SCENARIO.fee_micro_usdc, "entryMicroUsdc": ENTRY_USDC,
        },
        "sklearnVersion": sklearnVersion,
    }
    if datasetSource == BINANCE_SOURCE:
        report["datasetLicense"] = LICENSE
        report["datasetTerms"] = TERMS
        report["use"] = "Binance Vision spot data. Non-commercial offline research. No live trading use."
    parameters = {
        "mean": scaler.mean_.tolist(),
        "scale": scaler.scale_.tolist(),
        "coefficients": estimator.coef_[0].tolist(),
        "intercept": float(estimator.intercept_[0]),
    }
    return report, parameters


def saveCandidate(directory, report, parameters):
    directory.mkdir(parents=True, exist_ok=True)
    filename = f"candidate-{uuid4().hex}.json"
    temp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as output:
            temp = Path(output.name)
            json.dump({"report": report, "model": parameters}, output, indent=2, allow_nan=False)
            output.write("\n")
        os.replace(temp, directory / filename)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return filename


class Training:
    def __init__(self, directory):
        self.directory = directory
        self.lock = Lock()
        self.result = {"state": "idle"}

    def run(self, source):
        with self.lock:
            if self.result["state"] == "running":
                raise ValueError("A training run is already in progress.")
            self.result = {"state": "running"}
        try:
            report, parameters = fitCandidate(source)
            report["sourceSha256"] = sha256(source).hexdigest() if source is not None else None
            artifact = saveCandidate(self.directory, report, parameters) if source is not None else None
        except ValueError as error:
            self.result = {"state": "error", "error": str(error)}
            raise
        except OSError:
            self.result = {"state": "error", "error": "Could not save the local training candidate."}
            raise
        except Exception:
            self.result = {"state": "error", "error": "Training failed. Check the dashboard terminal."}
            raise
        result = {"state": "complete", "report": report, "artifact": artifact}
        self.result = result
        return result
