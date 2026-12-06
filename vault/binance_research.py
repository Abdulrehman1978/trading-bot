"""Reproduce the small, development-only SOLUSDC spot snapshot."""

import csv
import json
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from hashlib import sha256
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

from .run_baselines import WINDOWS
from .verify_hourly_bars import AVAILABILITY_DELAY, COLUMNS, HOUR, audit, parse_row, read_csv, utc_text, utc_timestamp

SOURCE = "binance-spot-research"
SPOT_COLUMNS = (*COLUMNS[:3], "binance_spot_trade_count", "sol_base_nano_units",
                "usdc_quote_micro_units", "vwap_usdc_per_sol")
LICENSE = "CC BY-NC-SA 4.0"
TERMS = "https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md"
ARCHIVE = "https://data.binance.vision/data/spot/monthly/klines/SOLUSDC/1h/"
MONTHS = ("2026-06", "2026-07", "2026-08")
START, END = map(utc_timestamp, ("2026-06-01", WINDOWS["holdout"][0]))
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
HOUR_US = HOUR // timedelta(microseconds=1)
OUT = Path("local/sol-usdc-binance-research")


def parseSpotRow(raw):
    if len(raw) != len(SPOT_COLUMNS):
        raise ValueError(f"expected {len(SPOT_COLUMNS)} spot columns")
    # the shared parser only needs the activity count to check volume consistency
    row = parse_row([*raw[:4], "0", "0", *raw[4:]])
    return (*row[:4], None, *row[5:])


def readSpotCsv(file, start, end):
    return read_csv(file, start, end, columns=SPOT_COLUMNS, parseRow=parseSpotRow)


def spotKline(row, start=START, end=END):
    if len(row) != 12:
        raise ValueError("unexpected Binance kline width")
    opened = int(row[0])
    at = EPOCH + timedelta(microseconds=opened)
    if not start <= at < end:
        return None
    if opened % HOUR_US or int(row[6]) != opened + HOUR_US - 1:
        raise ValueError("unexpected Binance kline UTC interval")
    closed = at + HOUR
    with localcontext() as context:
        context.prec = 64
        sol = int(Decimal(row[5]).scaleb(9).to_integral_exact())
        usdc = int(Decimal(row[7]).scaleb(6).to_integral_value(rounding=ROUND_HALF_EVEN))
        if Decimal(row[5]).scaleb(9) != sol:
            raise ValueError("base volume exceeds SOL nano-unit precision")
        price = f"{Decimal(usdc) * 1_000 / sol:.8f}" if sol > 0 else ""
    volume = ("", "", "") if sol == 0 and usdc == 0 else (str(sol), str(usdc), price)
    return (utc_text(at), utc_text(closed), utc_text(closed + AVAILABILITY_DELAY), row[8], *volume)


def fetch(url, limit):
    with urlopen(url, timeout=15) as response:
        payload = response.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("archive response exceeded the expected size")
    return payload


def snapshot(output):
    if output.exists():
        raise FileExistsError(f"snapshot already exists: {output}")
    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(SPOT_COLUMNS)
    sources = []
    for month in MONTHS:
        name = f"SOLUSDC-1h-{month}"
        url = ARCHIVE + name + ".zip"
        payload = fetch(url, 256 * 1024)
        digest = sha256(payload).hexdigest()
        checksum = fetch(url + ".CHECKSUM", 512).decode("ascii").split()
        if checksum != [digest, name + ".zip"]:
            raise ValueError(f"Binance checksum did not match {name}")
        sources.append({"url": url, "sha256": digest})
        with ZipFile(BytesIO(payload)) as archive:
            info = archive.getinfo(name + ".csv")
            if info.file_size > 512 * 1024:
                raise ValueError("unexpected size for spot archive contents")
            with archive.open(info) as binary, TextIOWrapper(binary, encoding="utf-8", newline="") as file:
                for raw in csv.reader(file, strict=True):
                    projected = spotKline(raw)
                    if projected is not None:
                        writer.writerow(projected)

    stream.seek(0)
    bars = readSpotCsv(stream, START, END)
    coverage = audit(bars, START, END, for_scoring=True)
    if not coverage["passed"]:
        raise ValueError(f"spot archive did not cover the expected development window: {coverage}")
    csvBytes = stream.getvalue().encode("utf-8")
    manifest = {
        "dataset": "binance-spot-solusdc-development-v1",
        "source": "Binance Vision SOLUSDC spot 1-hour klines",
        "license": LICENSE,
        "terms": TERMS,
        "use": "Non-commercial offline research. No live trading use.",
        "extracted_utc": utc_text(datetime.now(UTC)),
        "archives": sources,
        "columns": SPOT_COLUMNS,
        "coverage": coverage,
        "latest_bar_modeled_available_utc": utc_text(bars[max(bars)][2]),
        "availability": "Modeled at bar close plus two minutes. Provider delivery latency was not measured.",
        "vwap": "USDC quote volume divided by SOL base volume after rounding USDC to micro-units.",
        "csv_sha256": sha256(csvBytes).hexdigest(),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp:
        staged = Path(temp) / "snapshot"
        staged.mkdir()
        (staged / "hourly.csv").write_bytes(csvBytes)
        (staged / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        staged.rename(output)
    return manifest


if __name__ == "__main__":
    try:
        print(json.dumps(snapshot(OUT), indent=2))
    except (OSError, ValueError) as error:
        sys.exit(f"error: {error}")
