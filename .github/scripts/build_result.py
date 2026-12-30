#!/usr/bin/env python3
"""Combine the raw files a benchmark instance uploads into one results/ JSON document.

Usage: build_result.py <raw dir> <output dir> [--hashcat-benchmark-source <benchmark.c>]

<raw dir> holds what cdk/userdata/bootstrap.sh uploads: metadata.txt, hashcat-version.txt,
nvidia-smi.csv, backend-info.json, hash-info.json and benchmark.jsonl. The document is written to
<output dir>/<instance type>.<vMAJOR.MINOR.PATCH>.<runtime>.json.

hashcat's JSON output only contains the hash modes it benchmarked. Pass src/benchmark.c of the same
hashcat version to also record, and check, which modes of its default list were skipped.

If the benchmark is incomplete, nothing is written, the reason is printed as a GitHub Actions error,
and the exit code is 1. Problems that do not invalidate the benchmark are printed as warnings.
"""

import argparse
import csv
import json
import os
import re
import sys
from pathlib import Path

SCHEMA_VERSION = 1

# A run is incomplete when more than this share of hashcat's default list has no result.
MAX_SKIPPED_SHARE = 0.05

# hashcat reports a clock it cannot read as (u32) -1.
UNKNOWN_CLOCK = 4294967295

FILE_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*\.[a-z0-9-]+\.v\d+\.\d+\.\d+\.(cuda|opencl)\.json$")
DEFAULT_LIST = re.compile(r"DEFAULT_BENCHMARK_ALGORITHMS_BUF\[\]\s*=\s*\{(.*?)\}", re.DOTALL)


class Incomplete(Exception):
    """The instance did not produce a complete benchmark."""


def read_metadata(raw: Path) -> dict:
    path = raw / "metadata.txt"
    if not path.is_file():
        raise Incomplete("the instance uploaded no metadata.txt, so it stopped before the benchmark finished")
    metadata = {}
    for line in path.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep:
            metadata[key.strip()] = value.strip()
    return metadata


def hashcat_version(raw: Path) -> tuple:
    """Return (vMAJOR.MINOR.PATCH, full version string); dev builds add a git-describe suffix."""
    try:
        text = (raw / "hashcat-version.txt").read_text()
    except OSError:
        raise Incomplete("the instance uploaded no hashcat-version.txt") from None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    full = lines[-1] if lines else ""
    match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", full)
    if not match:
        raise Incomplete(f"cannot read the hashcat version from {full!r}")
    return "v" + ".".join(match.groups()), full


def read_json(path: Path, warnings: list):
    """hashcat's JSON document in a file, or None. hashcat prints warnings on stdout too, so a file
    may start with lines of text; the document starts at the first '{'."""
    try:
        text = path.read_text()
        value, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
        return value
    except (OSError, ValueError) as error:
        warnings.append(f"{path.name} holds no JSON document ({error}); left out of the result")
        return None


def default_hash_modes(source: Path):
    """The hash modes of hashcat's default benchmark list, from its src/benchmark.c, or None."""
    try:
        match = DEFAULT_LIST.search(source.read_text())
    except OSError:
        return None
    if not match:
        return None
    modes = [int(number) for number in re.findall(r"-?\d+", match.group(1))]
    return [mode for mode in modes if mode >= 0] or None  # the list ends with -1


def read_gpus(raw: Path, warnings: list) -> list:
    """nvidia-smi --query-gpu=index,name,driver_version,memory.total,power.limit,pci.bus_id."""
    path = raw / "nvidia-smi.csv"
    if not path.is_file():
        warnings.append("the instance uploaded no nvidia-smi.csv, so host.gpus is empty")
        return []

    def number(text):
        try:
            return float(text) if "." in text else int(text)
        except ValueError:
            return None  # e.g. "[N/A]"

    gpus = []
    for row in csv.reader(path.read_text().splitlines()):
        if len(row) < 6:
            continue
        index, name, driver, memory, power, bus_id = (field.strip() for field in row[:6])
        gpus.append({
            "index": number(index),
            "name": name,
            "driver_version": driver,
            "memory_total_mib": number(memory),
            "power_limit_w": number(power),
            "pci_bus_id": bus_id,
        })
    return gpus


def device_names(backend_info) -> dict:
    """hashcat device ID -> device name, from the backend sections of --backend-info."""
    names = {}
    if not isinstance(backend_info, dict):
        return names
    for section in backend_info.values():
        devices = section.get("BackendDevices") if isinstance(section, dict) else None
        for device in devices or []:
            digits = re.sub(r"\D", "", str(device.get("DeviceID", "")))
            if digits and device.get("Name"):
                names.setdefault(int(digits), device["Name"])
    return names


def clock(value):
    return None if value in (None, UNKNOWN_CLOCK) else value


def is_benchmark_record(record) -> bool:
    """A line of status_benchmark_json: devices that all carry the same hash_mode and a speed."""
    devices = record.get("devices") if isinstance(record, dict) else None
    if not devices or not all(isinstance(device, dict) for device in devices):
        return False
    if not all(isinstance(device.get("hash_mode"), int) and isinstance(device.get("speed"), int) for device in devices):
        return False
    return len({device["hash_mode"] for device in devices}) == 1


def read_benchmarks(raw: Path, hash_info: dict, names: dict, gpu_count: int) -> list:
    """One entry per hash mode from hashcat --benchmark --json: one JSON object per line."""
    path = raw / "benchmark.jsonl"
    if not path.is_file():
        raise Incomplete("the instance uploaded no benchmark.jsonl")

    results = {}
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        line = line.strip()
        if not line.startswith("{"):
            continue  # hashcat prints warnings on stdout as well
        try:
            record = json.loads(line)
        except ValueError as error:
            raise Incomplete(f"benchmark.jsonl line {number} is not valid JSON: {error}") from None
        if not is_benchmark_record(record):
            continue
        devices = record["devices"]
        hash_mode = devices[0]["hash_mode"]
        info = hash_info.get(str(hash_mode), {})
        results[hash_mode] = {
            "hash_mode": hash_mode,
            "name": info.get("name"),
            "category": info.get("category"),
            "slow_hash": info.get("slow_hash"),
            "speed": sum(device["speed"] for device in devices),  # hashes per second, all devices
            # hashcat leaves out a device it skipped for this mode, e.g. for lack of memory.
            "all_devices": len(devices) >= gpu_count,
            "devices": [{
                "device_id": device.get("device_id"),
                "name": names.get(device.get("device_id")),
                "speed": device["speed"],
                "exec_msec": device.get("exec_msec"),
                "corespeed_mhz": clock(device.get("corespeed")),
                "memoryspeed_mhz": clock(device.get("memoryspeed")),
            } for device in devices],
        }
    return [results[mode] for mode in sorted(results)]


def build(raw: Path, default_modes=None) -> tuple:
    """Return (file name, document, warnings) for a complete benchmark, else raise Incomplete."""
    warnings = []
    metadata = read_metadata(raw)

    exit_code = metadata.get("hashcat_exit_code", "")
    if exit_code != "0":
        raise Incomplete(f"hashcat --benchmark exited with code {exit_code or '(none)'}, so it aborted before finishing its list")

    instance_type = metadata.get("instance_type", "")
    runtime = metadata.get("runtime", "")
    version, version_full = hashcat_version(raw)
    name = f"{instance_type}.{version}.{runtime}.json"
    if not FILE_NAME.match(name):
        raise Incomplete(f"cannot build a valid file name from the metadata: {name!r}")

    backend_info = read_json(raw / "backend-info.json", warnings)
    hash_info = read_json(raw / "hash-info.json", warnings) or {}
    gpus = read_gpus(raw, warnings)

    results = read_benchmarks(raw, hash_info, device_names(backend_info), len(gpus))
    if not results:
        raise Incomplete("hashcat --benchmark produced no results")
    if not gpus:  # without nvidia-smi, compare with the most devices any mode reported
        most = max(len(result["devices"]) for result in results)
        for result in results:
            result["all_devices"] = len(result["devices"]) == most
    partial = [result["hash_mode"] for result in results if not result["all_devices"]]
    if partial and len(partial) == len(results):
        warnings.append(f"nvidia-smi reports {len(gpus)} GPUs, but hashcat benchmarked fewer devices for every hash mode")
    elif partial:
        warnings.append(f"hashcat left out a device for hash modes {partial}; their speed covers fewer devices")

    skipped = None
    if default_modes:
        benchmarked = {result["hash_mode"] for result in results}
        skipped = [mode for mode in default_modes if mode not in benchmarked]
        if len(skipped) > MAX_SKIPPED_SHARE * len(default_modes):
            raise Incomplete(f"{len(skipped)} of the {len(default_modes)} hash modes of hashcat's default list have no result: {skipped}")
    else:
        warnings.append(f"hashcat's default benchmark list for {version} is unknown, so skipped hash modes are not checked")

    document = {
        "schema_version": SCHEMA_VERSION,
        "instance_type": instance_type,
        "runtime": runtime,
        "hashcat": {"version": version, "version_full": version_full, "image": metadata.get("image")},
        "host": {
            "region": metadata.get("region"),
            "availability_zone": metadata.get("availability_zone"),
            "ami_id": metadata.get("ami_id"),
            "gpus": gpus,
        },
        "run": {
            "started_at": metadata.get("started_at"),
            "finished_at": metadata.get("finished_at"),
            "github_run_id": os.environ.get("GITHUB_RUN_ID"),
            "hash_mode_count": len(results),
            "default_hash_mode_count": len(default_modes) if default_modes else None,
            "skipped_hash_modes": skipped,
        },
        "backend_info": backend_info,
        "results": results,
    }
    return name, document, warnings


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("raw", type=Path, help="directory with the files the instance uploaded")
    parser.add_argument("out", type=Path, help="directory to write the result to")
    parser.add_argument("--hashcat-benchmark-source", type=Path, help="src/benchmark.c of the hashcat version used")
    args = parser.parse_args(argv[1:])

    default_modes = default_hash_modes(args.hashcat_benchmark_source) if args.hashcat_benchmark_source else None
    try:
        name, document, warnings = build(args.raw, default_modes)
    except Incomplete as reason:
        print(f"::error::The instance did not produce a complete benchmark: {reason}")
        return 1
    for warning in warnings:
        print(f"::warning::{warning}")
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / name).write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n")
    skipped = document["run"]["skipped_hash_modes"]
    print(f"Wrote {args.out / name}: {len(document['results'])} hash modes, skipped: {skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
