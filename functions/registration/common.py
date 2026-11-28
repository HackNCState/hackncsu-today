from datetime import datetime, timezone
import json
import base64
import binascii
from firebase_functions import https_fn
from firebase_admin import firestore, auth
from firebase_functions.params import StringParam
from functions.common import ApiError

APP_BASE_URL = StringParam(
    "LANDING_PAGE_URL",
    default="https://hackncstate.org",
    description="Base URL of the landing page, used for constructing links in emails and redirects.",
) # http://localhost:4321 during testing
OPENS_AT = datetime.fromisoformat("2026-12-01T00:00:00-05:00")
CLOSES_AT = datetime.fromisoformat("2027-02-01T00:00:00-05:00")
MAX_RESUME_BYTES = 5 * 1024 * 1024
PENDING_TTL_HOURS = 24

GENERIC_SENT_MESSAGE = (
    "Check your inbox for an email with your confirmation or registration link. "
    "If you don't see it within a couple minutes, check your spam folder."
)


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
    if current < OPENS_AT:
        raise ApiError(
            403,
            "Registration for Hack_NCState 2027 has not opened yet.",
            code="registration_not_open",
        )
    if current >= CLOSES_AT:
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
    )
