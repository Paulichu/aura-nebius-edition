"""IrisVerify-style verification: consent, zero biometric storage, concept.

No real biometric data is used anywhere in these tests — the point is
that the code refuses it.
"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aura.core import Store, execute_tool
from aura.verification import (
    VerificationGate,
    receipt_is_current,
    reject_biometric_payload,
)


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class VerificationGateTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.gate = VerificationGate(now_fn=self.clock)

    def start(self):
        return self.gate.start("approve a payment", consent=True)

    def test_consent_required_to_start(self):
        with self.assertRaises(ValueError):
            self.gate.start("approve a payment", consent=False)

    def test_purpose_required(self):
        with self.assertRaises(ValueError):
            self.gate.start("  ", consent=True)

    def test_challenge_is_concept_only_zero_storage(self):
        challenge = self.start()
        self.assertTrue(challenge["concept_only"])
        self.assertFalse(challenge["camera_used"])
        self.assertFalse(challenge["biometric_data_received"])
        self.assertFalse(challenge["biometric_data_stored"])
        self.assertFalse(challenge["identity_proven"])

    def test_confirm_returns_zero_storage_receipt(self):
        challenge = self.start()
        receipt = self.gate.confirm(
            challenge["challenge_id"], consent=True, presence_attested=True
        )
        self.assertEqual(receipt["status"], "verified_consent_presence")
        self.assertFalse(receipt["biometric_data_received"])
        self.assertFalse(receipt["biometric_data_stored"])
        self.assertFalse(receipt["identity_proven"])
        self.assertTrue(receipt_is_current(receipt, now=self.clock()))

    def test_challenge_is_single_use(self):
        challenge = self.start()
        self.gate.confirm(challenge["challenge_id"], True, True)
        with self.assertRaises(ValueError):
            self.gate.confirm(challenge["challenge_id"], True, True)

    def test_expired_challenge_refused(self):
        challenge = self.start()
        self.clock.advance(301)
        with self.assertRaises(ValueError):
            self.gate.confirm(challenge["challenge_id"], True, True)

    def test_consent_and_presence_required_to_confirm(self):
        challenge = self.start()
        with self.assertRaises(ValueError):
            self.gate.confirm(challenge["challenge_id"], consent=False, presence_attested=True)
        challenge = self.start()
        with self.assertRaises(ValueError):
            self.gate.confirm(challenge["challenge_id"], consent=True, presence_attested=False)

    def test_biometric_payload_refused(self):
        for payload in (
            {"iris_template": "x"},
            {"image_base64": "x"},
            {"nested": {"embedding": [0.1]}},
        ):
            with self.assertRaises(ValueError):
                reject_biometric_payload(payload)
            with self.assertRaises(ValueError):
                self.gate.start("p", True, payload=payload)
        challenge = self.start()
        with self.assertRaises(ValueError):
            self.gate.confirm(
                challenge["challenge_id"], True, True, payload={"face_image": "x"}
            )

    def test_receipt_expires(self):
        challenge = self.start()
        receipt = self.gate.confirm(challenge["challenge_id"], True, True)
        self.clock.advance(601)
        self.assertFalse(receipt_is_current(receipt, now=self.clock()))


class VerificationStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_file = Path(self.tmp.name) / "data.json"
        self.store = Store(self.data_file)
        self.clock = Clock()
        self.gate = VerificationGate(now_fn=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def receipt(self):
        challenge = self.gate.start("approve a payment", True)
        return self.gate.confirm(challenge["challenge_id"], True, True)

    def test_receipt_stored_without_biometric_data(self):
        # Receipt timestamps use the test clock (2026-12-22); store check
        # uses real now, so build a receipt valid in real time instead.
        gate = VerificationGate()
        challenge = gate.start("approve a payment", True)
        receipt = gate.confirm(challenge["challenge_id"], True, True)
        stored = self.store.record_verification(receipt)
        self.assertFalse(stored["biometric_data_stored"])
        self.assertTrue(self.store.has_current_verification(stored["id"]))
        on_disk = json.loads(self.data_file.read_text(encoding="utf-8"))
        blob = json.dumps(on_disk).lower()
        for forbidden in ("iris_template", "image_base64", "embedding", "face_image"):
            self.assertNotIn(forbidden, blob)
        self.assertEqual(self.store.stats()["verifications"], 1)

    def test_store_refuses_biometric_or_invalid_receipt(self):
        with self.assertRaises(ValueError):
            self.store.record_verification({"iris_template": "x"})
        with self.assertRaises(ValueError):
            self.store.record_verification({"id": "x", "status": "verified"})
        self.assertFalse(self.store.has_current_verification("missing"))
        self.assertFalse(self.store.has_current_verification(""))

    def test_request_verification_tool_does_not_verify(self):
        result = execute_tool(
            self.store, "request_verification", {"purpose": "approve a payment"}
        )
        self.assertIn("not performed", result)
        self.assertIn("zero-biometric-storage", result)
        self.assertIn("identity not proven", result)
        self.assertEqual(self.store.data["verifications"], [])


if __name__ == "__main__":
    unittest.main()
