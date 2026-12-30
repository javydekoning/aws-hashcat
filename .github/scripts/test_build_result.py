"""Tests for build_result.py. Run: python3 -m unittest discover -s .github/scripts"""

import json
import tempfile
import unittest
from pathlib import Path

import build_result

METADATA = """runtime=cuda
instance_type=g4dn.12xlarge
availability_zone=us-east-1b
region=us-east-1
ami_id=ami-0123456789abcdef0
image=ghcr.io/javydekoning/hashcat@sha256:237e1f90
started_at=2026-12-30T17:57:40Z
finished_at=2026-12-30T18:23:55Z
hashcat_exit_code=0
"""

# Entries as hashcat v8.1.0 --hash-info --json prints them, trimmed to the fields that are used.
HASH_INFO = {
    "0": {"name": "MD5", "category": "Raw Hash", "slow_hash": False},
    "100": {"name": "SHA1", "category": "Raw Hash", "slow_hash": False},
}

# One line per hash mode, as hashcat v8.1.0 --benchmark --json prints it (status_benchmark_json).
BENCHMARK = (
    '{ "devices": [ { "device_id": 1, "hash_mode": 100, "corespeed": 1590, "memoryspeed": 5000, "exec_msec": 64.30, "speed": 7000000000 },'
    ' { "device_id": 2, "hash_mode": 100, "corespeed": 4294967295, "memoryspeed": 4294967295, "exec_msec": 64.10, "speed": 7100000000 } ] }\n'
    '{ "devices": [ { "device_id": 1, "hash_mode": 0, "corespeed": 1590, "memoryspeed": 5000, "exec_msec": 63.55, "speed": 21000000000 },'
    ' { "device_id": 2, "hash_mode": 0, "corespeed": 1590, "memoryspeed": 5000, "exec_msec": 63.60, "speed": 21500000000 } ] }\n'
)

NVIDIA_SMI = (
    "0, Tesla T4, 620.70.10, 15360, 70.00, 00000000:00:1B.0\n"
    "1, Tesla T4, 620.70.10, 15360, [N/A], 00000000:00:1C.0\n"
)

BACKEND_INFO = {
    "SystemInfo": {"OS": {"Name": "Linux"}},
    "CUDAInfo": {
        "Version": "13.5",
        "BackendDevices": [{"DeviceID": "01", "Name": "Tesla T4"}, {"DeviceID": "02", "Name": "Tesla T4"}],
    },
}

# The shape of DEFAULT_BENCHMARK_ALGORITHMS_BUF in hashcat's src/benchmark.c.
BENCHMARK_C = """
static const int DEFAULT_BENCHMARK_ALGORITHMS_BUF[] =
{
  0,
  100,
  -1,
};
"""


class BuildResultTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.raw = Path(self._tmp.name)
        self.write(
            **{
                "metadata.txt": METADATA,
                "hashcat-version.txt": "v8.1.0\n",
                "hash-info.json": json.dumps(HASH_INFO),
                "backend-info.json": json.dumps(BACKEND_INFO),
                "benchmark.jsonl": BENCHMARK,
                "nvidia-smi.csv": NVIDIA_SMI,
            }
        )

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, **files):
        for name, content in files.items():
            (self.raw / name).write_text(content)

    def build(self, default_modes=(0, 100)):
        return build_result.build(self.raw, list(default_modes) if default_modes else None)

    def assert_incomplete(self, fragment, **kwargs):
        with self.assertRaises(build_result.Incomplete) as caught:
            self.build(**kwargs)
        self.assertIn(fragment, str(caught.exception))

    def test_complete_benchmark(self):
        name, doc, warnings = self.build()

        self.assertEqual(name, "g4dn.12xlarge.v8.1.0.cuda.json")
        self.assertEqual(warnings, [])
        self.assertEqual(doc["schema_version"], 1)
        self.assertEqual(doc["instance_type"], "g4dn.12xlarge")
        self.assertEqual(doc["hashcat"]["version"], "v8.1.0")
        self.assertEqual(doc["host"]["ami_id"], "ami-0123456789abcdef0")
        self.assertEqual(doc["backend_info"], BACKEND_INFO)
        self.assertEqual(doc["run"]["hash_mode_count"], 2)
        self.assertEqual(doc["run"]["default_hash_mode_count"], 2)
        self.assertEqual(doc["run"]["skipped_hash_modes"], [])

        md5, sha1 = doc["results"]  # sorted by hash mode
        self.assertEqual((md5["hash_mode"], md5["name"], md5["category"]), (0, "MD5", "Raw Hash"))
        self.assertEqual(md5["speed"], 42500000000)  # sum over both devices
        self.assertTrue(md5["all_devices"])
        self.assertEqual([d["name"] for d in md5["devices"]], ["Tesla T4", "Tesla T4"])
        self.assertEqual(sha1["devices"][1]["corespeed_mhz"], None)  # hashcat's (u32) -1
        self.assertEqual(sha1["devices"][0]["exec_msec"], 64.3)

        gpu0, gpu1 = doc["host"]["gpus"]
        self.assertEqual((gpu0["name"], gpu0["driver_version"], gpu0["memory_total_mib"]), ("Tesla T4", "620.70.10", 15360))
        self.assertEqual((gpu0["power_limit_w"], gpu1["power_limit_w"]), (70.0, None))

    def test_default_list_is_read_from_benchmark_c(self):
        source = self.raw / "benchmark.c"
        source.write_text(BENCHMARK_C)
        self.assertEqual(build_result.default_hash_modes(source), [0, 100])
        source.write_text("int main (void) { return 0; }")
        self.assertIsNone(build_result.default_hash_modes(source))
        self.assertIsNone(build_result.default_hash_modes(self.raw / "missing.c"))

    def test_skipped_modes_are_recorded(self):
        default = list(range(1000, 1038)) + [0, 100]  # 40 modes, 38 of them without a result
        self.assert_incomplete("38 of the 40 hash modes", default_modes=default)

        default = [0, 100] + list(range(1000, 1019))  # 21 modes, 19 skipped: still over 5%
        self.assert_incomplete("19 of the 21", default_modes=default)

        default = [0, 100, 35400]  # 1 of 3 skipped is over 5% too
        self.assert_incomplete("1 of the 3", default_modes=default)

    def test_one_skipped_mode_in_a_long_list_is_accepted(self):
        lines = [BENCHMARK]
        for mode in range(1000, 1019):  # 21 benchmarked modes
            lines.append(f'{{ "devices": [ {{ "device_id": 1, "hash_mode": {mode}, "exec_msec": 1.0, "speed": 5 }},'
                         f' {{ "device_id": 2, "hash_mode": {mode}, "exec_msec": 1.0, "speed": 5 }} ] }}\n')
        self.write(**{"benchmark.jsonl": "".join(lines)})
        _, doc, _ = self.build(default_modes=[0, 100, 35400] + list(range(1000, 1019)))  # 22 modes
        self.assertEqual(doc["run"]["skipped_hash_modes"], [35400])

    def test_unknown_default_list_is_a_warning(self):
        _, doc, warnings = self.build(default_modes=None)
        self.assertIsNone(doc["run"]["skipped_hash_modes"])
        self.assertIn("default benchmark list for v8.1.0 is unknown", warnings[0])

    def test_partial_device_set_is_flagged(self):
        partial = '{ "devices": [ { "device_id": 1, "hash_mode": 100, "corespeed": 1590, "memoryspeed": 5000, "exec_msec": 64.30, "speed": 7000000000 } ] }\n'
        self.write(**{"benchmark.jsonl": BENCHMARK.splitlines()[1] + "\n" + partial})
        _, doc, warnings = self.build()
        md5, sha1 = doc["results"]
        self.assertTrue(md5["all_devices"])
        self.assertFalse(sha1["all_devices"])
        self.assertIn("left out a device for hash modes [100]", warnings[0])

    def test_device_count_mismatch_is_a_warning(self):
        self.write(**{"nvidia-smi.csv": NVIDIA_SMI + "2, Tesla T4, 620.70.10, 15360, 70.00, 00000000:00:1D.0\n"})
        _, doc, warnings = self.build()
        self.assertEqual([r["all_devices"] for r in doc["results"]], [False, False])
        self.assertIn("nvidia-smi reports 3 GPUs", warnings[0])

    def test_partial_device_set_without_nvidia_smi(self):
        (self.raw / "nvidia-smi.csv").unlink()
        partial = '{ "devices": [ { "device_id": 1, "hash_mode": 100, "exec_msec": 64.30, "speed": 7000000000 } ] }\n'
        self.write(**{"benchmark.jsonl": BENCHMARK.splitlines()[1] + "\n" + partial})
        _, doc, warnings = self.build()
        self.assertEqual([r["all_devices"] for r in doc["results"]], [True, False])
        self.assertIn("no nvidia-smi.csv", warnings[0])

    def test_dev_build_version_is_shortened(self):
        self.write(**{"hashcat-version.txt": "v6.2.6-591-g4734d112b\n"})
        name, doc, _ = self.build()
        self.assertEqual(name, "g4dn.12xlarge.v6.2.6.cuda.json")
        self.assertEqual(doc["hashcat"]["version_full"], "v6.2.6-591-g4734d112b")

    def test_aborted_benchmark_is_rejected(self):
        self.write(**{"metadata.txt": METADATA.replace("hashcat_exit_code=0", "hashcat_exit_code=255")})
        self.assert_incomplete("exited with code 255")

    def test_missing_metadata_is_rejected(self):
        (self.raw / "metadata.txt").unlink()
        self.assert_incomplete("no metadata.txt")

    def test_missing_instance_type_is_rejected(self):
        self.write(**{"metadata.txt": METADATA.replace("instance_type=g4dn.12xlarge", "instance_type=")})
        self.assert_incomplete("valid file name")

    def test_missing_version_is_rejected(self):
        (self.raw / "hashcat-version.txt").unlink()
        self.assert_incomplete("no hashcat-version.txt")

    def test_empty_benchmark_is_rejected(self):
        self.write(**{"benchmark.jsonl": ""})
        self.assert_incomplete("no results")

    def test_broken_json_line_is_rejected(self):
        self.write(**{"benchmark.jsonl": BENCHMARK + '{ "devices": [ { "device_id": 1,\n'})
        self.assert_incomplete("line 3 is not valid JSON")

    def test_other_lines_and_objects_are_skipped(self):
        status = '{ "session": "hashcat", "devices": [ { "device_id": 1, "speed": 5, "temp": 50 } ] }\n'
        self.write(**{"benchmark.jsonl": "* Device #01: Kernel create failed.\n" + status + BENCHMARK})
        _, doc, _ = self.build()
        self.assertEqual(doc["run"]["hash_mode_count"], 2)

    def test_warning_text_before_backend_info_is_ignored(self):
        self.write(**{"backend-info.json": "nvmlDeviceGetFanSpeed(): Not Supported\n\n" + json.dumps(BACKEND_INFO)})
        _, doc, warnings = self.build()
        self.assertEqual(doc["backend_info"], BACKEND_INFO)
        self.assertEqual(warnings, [])

    def test_unreadable_backend_info_is_a_warning(self):
        self.write(**{"backend-info.json": "No devices found/left.\n"})
        _, doc, warnings = self.build()
        self.assertIsNone(doc["backend_info"])
        self.assertIn("backend-info.json holds no JSON document", warnings[0])
        self.assertIsNone(doc["results"][0]["devices"][0]["name"])

    def test_unknown_hash_mode_has_no_name(self):
        self.write(**{"hash-info.json": "{}"})
        _, doc, _ = self.build()
        self.assertIsNone(doc["results"][0]["name"])

    def test_main_writes_only_complete_results(self):
        source = self.raw / "benchmark.c"
        source.write_text(BENCHMARK_C)
        with tempfile.TemporaryDirectory() as out:
            args = ["build_result.py", str(self.raw), out, "--hashcat-benchmark-source", str(source)]
            self.assertEqual(build_result.main(args), 0)
            written = json.loads((Path(out) / "g4dn.12xlarge.v8.1.0.cuda.json").read_text())
            self.assertEqual(written["run"]["skipped_hash_modes"], [])

        self.write(**{"metadata.txt": METADATA.replace("hashcat_exit_code=0", "hashcat_exit_code=255")})
        with tempfile.TemporaryDirectory() as out:
            self.assertEqual(build_result.main(["build_result.py", str(self.raw), out]), 1)
            self.assertEqual(list(Path(out).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
