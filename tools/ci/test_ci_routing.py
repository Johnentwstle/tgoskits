import tempfile
import unittest
from pathlib import Path

from tools.ci.check_ci_routing import check_mirrored_payload_consistency


class MirroredPayloadTests(unittest.TestCase):
    def test_shared_payload_discovery_does_not_need_case_names(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            smoke = root / "apps/starry/generated-case"
            benchmark = root / "tests/benchmarks/starry/generated-case"
            smoke.mkdir(parents=True)
            benchmark.mkdir(parents=True)
            (smoke / "payload.sh").write_text("same\n", encoding="utf-8")
            (benchmark / "payload.sh").write_text("same\n", encoding="utf-8")
            self.assertEqual(check_mirrored_payload_consistency(root), [])
            (benchmark / "payload.sh").write_text("changed\n", encoding="utf-8")
            errors = check_mirrored_payload_consistency(root)
            self.assertEqual(len(errors), 1)
            self.assertIn("generated-case/payload.sh", errors[0])

            (smoke / "payload.sh").unlink()
            errors = check_mirrored_payload_consistency(root)
            self.assertEqual(len(errors), 1)
            self.assertIn("missing mirrored benchmark payload file", errors[0])

    def test_shared_build_configuration_must_remain_consistent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            smoke = root / "apps/starry/generated-case"
            benchmark = root / "tests/benchmarks/starry/generated-case"
            smoke.mkdir(parents=True)
            benchmark.mkdir(parents=True)
            (smoke / "build-x86_64-unknown-none.toml").write_text(
                "features = []\n", encoding="utf-8"
            )
            (benchmark / "build-x86_64-unknown-none.toml").write_text(
                "features = []\n", encoding="utf-8"
            )
            (smoke / "qemu-x86_64.toml").write_text("{}\n", encoding="utf-8")
            (benchmark / "qemu-x86_64-benchmark.toml").write_text(
                "{}\n", encoding="utf-8"
            )

            self.assertEqual(check_mirrored_payload_consistency(root), [])
            (benchmark / "build-x86_64-unknown-none.toml").write_text(
                "features = ['changed']\n", encoding="utf-8"
            )
            errors = check_mirrored_payload_consistency(root)
            self.assertEqual(len(errors), 1)
            self.assertIn("build-x86_64-unknown-none.toml", errors[0])
            (benchmark / "build-x86_64-unknown-none.toml").unlink()
            errors = check_mirrored_payload_consistency(root)
            self.assertEqual(len(errors), 1)
            self.assertIn("missing mirrored benchmark payload file", errors[0])
