"""IrisVerify-style verification gate for Aura — concept only.

Canonical IrisVerify principle: zero-biometric-storage, biometric data
is not stored.

Honest scope of this trimmed edition: there is NO camera access, NO
iris scan and NO biometric matching here, and no identity is proven.
What exists is the consent-first shape of the flow:

1. The user explicitly consents to a verification for a stated purpose.
2. An ephemeral, single-use challenge is issued (memory only, expires).
3. The user attests their presence and consents again to confirm.
4. A non-biometric receipt is recorded (purpose, timestamps, method,
   result) so a sensitive approval can require a recent verification.

Biometric payloads (images, iris/face templates, embeddings, ...) are
refused outright: this code never receives, processes or stores them.
A real IrisVerify integration would perform the biometric check
on-device and return only a yes/no result — that part is NOT in this
edition and must not be claimed as working.
"""
from __future__ import annotations

import secrets
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

METHOD = "irisverify_concept_consent_presence"
CHALLENGE_TTL_SECONDS = 300  # 5 minutes to confirm
RECEIPT_VALID_SECONDS = 600  # 10 minutes to use for a sensitive approval
MAX_PURPOSE_CHARS = 200
MAX_PENDING_CHALLENGES = 20

# Any of these keys in a verification payload means someone is trying to
# send biometric material. Refuse it: zero biometric storage starts with
# never receiving it.
FORBIDDEN_BIOMETRIC_KEYS = frozenset(
    {
        "biometric",
        "biometrics",
        "iris",
        "iris_image",
        "iris_template",
        "eye_image",
        "face",
        "face_image",
        "face_template",
        "fingerprint",
        "template",
        "embedding",
        "embeddings",
        "image",
        "image_base64",
        "photo",
        "scan",
        "raw_sample",
        "sample",
    }
)


def reject_biometric_payload(payload: Any) -> None:
    """Raise ValueError if a payload carries any biometric-looking field."""
    if isinstance(payload, dict):
        for key, value in payload.items():
            if str(key).strip().lower() in FORBIDDEN_BIOMETRIC_KEYS:
                raise ValueError(
                    "Biometric data refused: this verification is "
                    "zero-biometric-storage and never receives biometric "
                    f"data (field '{key}')."
                )
            reject_biometric_payload(value)
    elif isinstance(payload, (list, tuple)):
        for item in payload:
            reject_biometric_payload(item)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class VerificationGate:
    """Ephemeral consent + presence challenges. Nothing biometric, ever.

    Challenges live only in RAM and are single-use. `now_fn` is
    injectable for tests.
    """

    def __init__(self, now_fn: Callable[[], datetime] = _now):
        self._now = now_fn
        self._lock = threading.Lock()
        self._challenges: Dict[str, Dict[str, Any]] = {}

    def _prune_locked(self, now: datetime) -> None:
        expired = [
            cid for cid, c in self._challenges.items() if c["expires_at"] <= now
        ]
        for cid in expired:
            del self._challenges[cid]

    def start(
        self,
        purpose: str,
        consent: bool,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Issue a challenge. Explicit consent is mandatory."""
        reject_biometric_payload(payload or {})
        if consent is not True:
            raise ValueError(
                "Explicit consent is required before verification starts."
            )
        purpose = (purpose or "").strip()[:MAX_PURPOSE_CHARS]
        if not purpose:
            raise ValueError("A purpose is required: say what this verifies.")
        now = self._now()
        challenge = {
            "challenge_id": secrets.token_hex(16),
            "purpose": purpose,
            "created_at": now,
            "expires_at": now + timedelta(seconds=CHALLENGE_TTL_SECONDS),
        }
        with self._lock:
            self._prune_locked(now)
            if len(self._challenges) >= MAX_PENDING_CHALLENGES:
                raise ValueError("Too many pending verifications; try again shortly.")
            self._challenges[challenge["challenge_id"]] = challenge
        return {
            "challenge_id": challenge["challenge_id"],
            "purpose": purpose,
            "method": METHOD,
            "concept_only": True,
            "camera_used": False,
            "biometric_data_received": False,
            "biometric_data_stored": False,
            "identity_proven": False,
            "expires_at": challenge["expires_at"].isoformat(),
            "instructions": (
                "Concept only: no camera, no iris scan, no biometric data. "
                "Confirm your presence and consent to complete this "
                "IrisVerify-style check. This does not prove identity."
            ),
        }

    def confirm(
        self,
        challenge_id: str,
        consent: bool,
        presence_attested: bool,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Confirm a challenge and return a non-biometric receipt.

        The challenge is consumed whether confirmation succeeds or the
        consent/presence answers are missing after a valid challenge id
        is presented — no retrying the same challenge.
        """
        reject_biometric_payload(payload or {})
        now = self._now()
        with self._lock:
            self._prune_locked(now)
            challenge = self._challenges.pop(challenge_id or "", None)
        if challenge is None:
            raise ValueError("Unknown or expired verification challenge.")
        if consent is not True:
            raise ValueError("Explicit consent is required to confirm verification.")
        if presence_attested is not True:
            raise ValueError("Presence attestation is required to confirm verification.")
        return {
            "id": uuid.uuid4().hex[:12],
            "purpose": challenge["purpose"],
            "method": METHOD,
            "status": "verified_consent_presence",
            "concept_only": True,
            "camera_used": False,
            "biometric_data_received": False,
            "biometric_data_stored": False,
            "identity_proven": False,
            "verified_at": now.isoformat(),
            "valid_until": (now + timedelta(seconds=RECEIPT_VALID_SECONDS)).isoformat(),
        }


def receipt_is_current(receipt: Optional[Dict[str, Any]], now: Optional[datetime] = None) -> bool:
    """True only for a well-formed, unexpired, zero-storage receipt."""
    if not isinstance(receipt, dict):
        return False
    if receipt.get("status") != "verified_consent_presence":
        return False
    if receipt.get("biometric_data_stored") is not False:
        return False
    if receipt.get("biometric_data_received") is not False:
        return False
    try:
        valid_until = datetime.fromisoformat(str(receipt.get("valid_until", "")))
    except ValueError:
        return False
    if valid_until.tzinfo is None:
        valid_until = valid_until.replace(tzinfo=timezone.utc)
    return valid_until > (now or _now())
