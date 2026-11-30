from datetime import datetime, timezone
import json
import base64
import binascii
import logging
from typing import Any
from firebase_functions import https_fn
from firebase_admin import firestore, auth, storage
from firebase_functions.params import StringParam
from pydantic import ValidationError
from common import ORGANIZER_EMAILS, ApiError
from registration.schemas import SubmitPendingRequest

APP_BASE_URL = StringParam(
    "LANDING_PAGE_URL",
    default="https://hackncstate.org",
    description="Base URL of the landing page, used for constructing links in emails and redirects.",
)  # http://localhost:4321 during testing
OPENS_AT = StringParam(
    "OPENS_AT",
    default="2026-12-01T00:00:00-05:00",
    description="The datetime when registration opens.",
) # 2026-11-28 during testing
CLOSES_AT = StringParam(
    "CLOSES_AT",
    default="2027-02-06T00:00:00-05:00",
    description="The datetime when registration closes.",
) # TODO: if we are doing on the spot registration, we might need to adjust this date accordingly
MAX_RESUME_BYTES = 5 * 1024 * 1024
PENDING_TTL_HOURS = 24


def is_already_registered(email: str) -> bool:
    db = firestore.client()

    try:
        user = auth.get_user_by_email(email)
    except auth.UserNotFoundError:
        return False

    return db.collection("users").document(user.uid).get().exists


def decode_resume_pdf(b64_data: str) -> bytes:
    try:
        pdf_bytes = base64.b64decode(b64_data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ApiError(
            400,
            "Invalid resume PDF encoding.",
            code="invalid_resume",
            field_errors={"resumePath": "Please re-attach a valid PDF file."},
        ) from exc

    if not (0 < len(pdf_bytes) <= MAX_RESUME_BYTES):
        raise ApiError(
            400,
            "Resume PDF must be 5 MB or smaller.",
            code="resume_too_large",
            field_errors={"resumePath": "Resume PDF must be 5 MB or smaller."},
        )

    if not pdf_bytes.startswith(b"%PDF-"):
        raise ApiError(
            400,
            "Resume must be a valid PDF file.",
            code="invalid_resume_type",
            field_errors={"resumePath": "Resume must be a PDF file."},
        )

    return pdf_bytes


def assert_registration_open(now: datetime | None = None) -> None:
    current = now or datetime.now(timezone.utc)
    if current < datetime.fromisoformat(OPENS_AT.value):
        raise ApiError(
            403,
            "Registration for Hack_NCState 2027 has not opened yet.",
            code="registration_not_open",
        )
    if current >= datetime.fromisoformat(CLOSES_AT.value):
        raise ApiError(
            403,
            "Registration for Hack_NCState 2027 is closed.",
            code="registration_closed",
        )


def json_response(body: dict, status: int = 200) -> https_fn.Response:  # type: ignore[reportPrivateImportUsage]
    return https_fn.Response(  # type: ignore[reportPrivateImportUsage]
        json.dumps(body),
        status=status,
        content_type="application/json",
        headers={
            "Cache-Control": "private, no-store, max-age=0, must-revalidate",
            "Vary": "Origin, Authorization",
        },
    )


def require_post_json(req: https_fn.Request) -> dict[str, Any]:  # type: ignore[reportPrivateImportUsage]
    if req.method != "POST":
        raise ApiError(405, "Method not allowed.", code="method_not_allowed")

    data = req.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "Invalid JSON request body.", code="invalid_json")
    return data

def verify_organizer(req: https_fn.Request) -> tuple[str, str]:  # type: ignore[reportPrivateImportUsage]
    uid, email = verify_bearer_token(req)
    organizer_emails = {
        e.strip().lower() for e in ORGANIZER_EMAILS.value.split(",") if e.strip()
    }

    if email not in organizer_emails:
        raise ApiError(
            403,
            "You are not authorized to perform this action.",
            code="forbidden",
        )

    return uid, email


def verify_bearer_token(req: https_fn.Request) -> tuple[str, str]:  # type: ignore[reportPrivateImportUsage]
    """Verifies the Firebase ID token from Authorization: Bearer <token> and returns (uid, email)."""

    auth_header = req.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise ApiError(
            401, "Missing or invalid authorization header.", code="unauthorized"
        )

    id_token = auth_header.removeprefix("Bearer ").strip()
    if not id_token:
        raise ApiError(401, "Missing authorization token.", code="unauthorized")

    try:
        decoded = auth.verify_id_token(id_token, clock_skew_seconds=5)
    except Exception as exc:
        raise ApiError(
            401,
            "Your sign-in session is invalid or has expired. Please try again.",
            code="unauthorized",
        ) from exc

    uid = str(decoded.get("uid", "")).strip()
    email = str(decoded.get("email", "")).strip().lower()
    if not uid or not email:
        raise ApiError(
            401,
            "Unable to verify your email identity from this session.",
            code="unauthorized",
        )

    if decoded.get("email_verified") is not True:
        raise ApiError(
            401,
            "Please verify your email address before continuing.",
            code="email_not_verified",
        )

    return uid, email


def to_iso_string(value: Any, fallback: str) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        return value
    return fallback


def serialize_registration_record(uid: str, raw: dict[str, Any]) -> dict[str, Any]:
    """Formats a Firestore users/{uid} document to match RegistrationRecordSchema on frontend."""
    now_iso = datetime.now(timezone.utc).isoformat()
    return {
        "uid": str(raw.get("uid") or uid),
        "status": raw.get("status", "registered"),
        "registration": raw.get("registration", {}),
        "createdAt": to_iso_string(raw.get("createdAt"), now_iso),
        "updatedAt": to_iso_string(raw.get("updatedAt"), now_iso),
    }

# they will be deleted automatically in 24h but we can expedite that
def delete_pending_resume_best_effort(pending_id: str, resume_path: str) -> None:
    expected_path = f"pending-resumes/{pending_id}/resume.pdf"
    if resume_path != expected_path:
        return
    try:
        blob = storage.bucket().blob(expected_path)
        if blob.exists():
            blob.delete()
    except Exception:
        logging.warning(
            "Failed to delete pending resume %s", expected_path, exc_info=True
        )


def delete_user_resume_best_effort(uid: str) -> None:
    path = f"resumes/{uid}/resume.pdf"
    try:
        blob = storage.bucket().blob(path)
        if blob.exists():
            blob.delete()
    except Exception:
        logging.warning("Failed to delete user resume %s", path, exc_info=True)


def api_error_response(exc: Exception) -> https_fn.Response:  # type: ignore[reportPrivateImportUsage]
    if isinstance(exc, ApiError):
        body: dict[str, Any] = {"message": exc.message}
        if exc.code:
            body["code"] = exc.code
        if exc.field_errors:
            body["fieldErrors"] = exc.field_errors
        return json_response(body, status=exc.status)

    logging.exception("Unhandled error in registration function")
    return json_response({"message": str(exc)}, status=500)
