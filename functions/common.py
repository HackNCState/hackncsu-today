from firebase_functions.params import SecretParam, StringParam
import requests
from firebase_functions import https_fn
import logging

FROM_EMAIL = "noreply@hackncstate.org"
FROM_NAME = "Hack_NCState Planning Committee"

ORGANIZER_EMAILS = StringParam(
    "ORGANIZER_EMAILS", description="Comma-separated list of organizer email addresses.",
    default="kkozturk@ncsu.edu,edperez@ncsu.edu,prajago5@ncsu.edu,etarlto@ncsu.edu",
)
TWILIO_API_SID = StringParam(
    "TWILIO_API_SID", description="SID for Twilio Email service."
)
TWILIO_API_SECRET = SecretParam("TWILIO_API_SECRET")
TURNSTILE_SECRET_KEY = SecretParam(
    "TURNSTILE_SECRET_KEY"
)  # for Cloudflare Turnstile verification during registration

TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TWILIO_EMAIL_URL = "https://comms.twilio.com/v1/Emails"


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        message: str,
        code: str | None = None,
        field_errors: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.field_errors = field_errors


def send_email(
    api_sid: str,
    api_secret: str,
    to: str,
    subject: str,
    html_content: str,
) -> None:
    if not api_sid or not api_secret:
        raise RuntimeError("TWILIO_API_SID and TWILIO_API_SECRET are not configured.")

    payload = {
        "from": {
            "address": FROM_EMAIL,
            "name": FROM_NAME,
        },
        "to": [
            {
                "address": to,
            }
        ],
        "content": {
            "subject": subject,
            "html": html_content,
        },
    }

    try:
        response = requests.post(
            TWILIO_EMAIL_URL,
            json=payload,
            auth=(api_sid.strip(), api_secret.strip()),
            timeout=10,
        )
    except requests.RequestException as exc:
        logging.exception("Twilio Email request failed for %s", to)
        raise RuntimeError("Failed to send email via Twilio Email.") from exc

    # POST /v1/Emails processes asynchronously and returns 202 Accepted on success
    if response.status_code >= 300:
        logging.error(
            "Twilio Email returned status %s for %s: %s",
            response.status_code,
            to,
            response.text,
        )
        raise RuntimeError(f"Twilio Email returned status {response.status_code}.")


def get_client_ip(req: https_fn.Request) -> str | None:  # type: ignore[reportPrivateImportUsage]
    forwarded_for = req.headers.get("X-Forwarded-For", "")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip() or None
    return req.remote_addr


def verify_turnstile(
    token: str | None,
    secret_key: str,
    remote_ip: str | None = None,
) -> None:
    if not token or not token.strip():
        raise ApiError(
            400,
            "Please complete the human verification check.",
            code="missing_turnstile_token",
        )

    if not secret_key:
        raise ApiError(
            500,
            "Verification service is misconfigured.",
            code="turnstile_not_configured",
        )

    form_data: dict[str, str] = {
        "secret": secret_key.strip(),
        "response": token.strip(),
    }
    if remote_ip:
        form_data["remoteip"] = remote_ip

    try:
        resp = requests.post(TURNSTILE_VERIFY_URL, data=form_data, timeout=5)
        resp.raise_for_status()
        result = resp.json()
    except requests.RequestException as exc:
        logging.warning("Turnstile siteverify request failed: %s", exc)
        raise ApiError(
            502,
            "Unable to verify human check right now. Please try again.",
            code="turnstile_unreachable",
        ) from exc

    if not isinstance(result, dict) or result.get("success") is not True:
        logging.info(
            "Turnstile verification rejected: %s",
            result.get("error-codes") if isinstance(result, dict) else result,
        )
        raise ApiError(
            400,
            "Human verification failed or expired. Please try again.",
            code="turnstile_failed",
        )

def is_organizer(email: str) -> bool:
    organizer_emails = {
        e.strip().lower() for e in ORGANIZER_EMAILS.value.split(",") if e.strip()
    }
    return email.strip().lower() in organizer_emails