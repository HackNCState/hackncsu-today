from datetime import datetime, timezone, timedelta
import html
import logging
import uuid

from firebase_functions import https_fn, options
from firebase_admin import firestore, auth, storage
from typing import Any
from registration.common import require_post_json, api_error_response
from pydantic import ValidationError

from common import (
    TWILIO_API_SID,
    TWILIO_API_SECRET,
    TURNSTILE_SECRET_KEY,
    get_client_ip,
    verify_turnstile,
    send_email,
    ApiError,
)
from registration.common import (
    assert_registration_open,
    json_response,
    is_already_registered,
    APP_BASE_URL,
    decode_resume_pdf,
    PENDING_TTL_HOURS,
)
from registration.schemas import SubmitPendingRequest

GENERIC_SENT_MESSAGE = (
    "We sent an email with your registration link. "
    "Please check your inbox and follow the instructions to complete your registration."
)


def validate_registration_data(data: dict[str, Any]) -> SubmitPendingRequest:
    try:
        return SubmitPendingRequest.model_validate(data)
    except ValidationError as exc:
        field_errors = {}
        for err in exc.errors():
            loc = ".".join(str(part) for part in err["loc"] if part != "registration")
            if loc and loc not in field_errors:
                field_errors[loc] = err["msg"]
        first_msg = (
            exc.errors()[0]["msg"] if exc.errors() else "Invalid registration data."
        )
        raise ApiError(400, first_msg, field_errors=field_errors)


# TODO: add dashboard ui for viewing confirmed registrations. and pending as well why not?
@https_fn.on_request(
    secrets=[TWILIO_API_SECRET, TURNSTILE_SECRET_KEY],
    cors=options.CorsOptions(
        cors_origins=[r"https://hackncstate\.org$", r"http://localhost:\d+$"],
        cors_methods=["POST"],
    ),
)
def submitPendingRegistration(req: https_fn.Request) -> https_fn.Response:  # type: ignore[reportPrivateImportUsage]
    try:
        data = require_post_json(req)
        if not isinstance(data, dict):
            raise ApiError(400, "Invalid JSON request body.", code="invalid_json")

        assert_registration_open()
        payload = validate_registration_data(data)

        verify_turnstile(
            payload.turnstileToken,
            TURNSTILE_SECRET_KEY.value,
            remote_ip=get_client_ip(req),
        )

        db = firestore.client()
        reg_data = payload.registration.model_dump()
        email = payload.registration.email
        safe_name = html.escape(payload.registration.firstName)

        # duplicate email check, if already registered, send a link to edit registration
        if is_already_registered(email):
            edit_link = auth.generate_sign_in_with_email_link(
                email,
                auth.ActionCodeSettings(
                    url=f"{APP_BASE_URL.value}/register/edit",
                    handle_code_in_app=True,
                ),
            )

            send_email(  # TODO: match styled HTML email template later
                TWILIO_API_SID.value,
                TWILIO_API_SECRET.value,
                email,
                "Edit your Hack_NCState 2027 registration",
                (
                    "<p>Hi there,</p>"
                    "<p>We received a registration request for this email, which is already registered for Hack_NCState 2027. "
                    f'Use <a clicktracking=off href="{html.escape(edit_link)}">this link</a> to sign in and review or update your information.</p>'
                    "<p>If you did not request this link, you can safely ignore this email.</p>"
                    "<p>Hack_NCState Planning Committee</p>"
                ),
            )

            return json_response(
                {"status": "edit_link_sent", "message": GENERIC_SENT_MESSAGE}
            )

        # decode and upload pdf to storage, if exists
        pending_id = str(uuid.uuid4())
        resume_path = ""
        blob = None

        # gcp will automatically clean up pending registrations within 24 hours
        if payload.registration.resumeConsent and payload.resumePdfBase64:
            pdf_bytes = decode_resume_pdf(payload.resumePdfBase64)
            resume_path = f"pending-resumes/{pending_id}/resume.pdf"
            blob = storage.bucket().blob(resume_path)
            blob.upload_from_string(pdf_bytes, content_type="application/pdf")

        reg_data["resumePath"] = resume_path

        # write pending registration to firestore and send confirmation email

        now = datetime.now(timezone.utc)
        # firestore will automatically delete this document after the expiresAt timestamp
        pending_ref = db.collection("pendingRegistrations").document(pending_id)
        pending_ref.set(
            {
                "email": email,
                "registration": reg_data,
                "createdAt": now,
                "expiresAt": now + timedelta(hours=PENDING_TTL_HOURS),
            }
        )

        try:
            confirm_link = auth.generate_sign_in_with_email_link(
                email,
                auth.ActionCodeSettings(
                    url=f"{APP_BASE_URL.value}/register/confirm?pendingId={pending_id}",
                    handle_code_in_app=True,
                ),
            )
            send_email(
                TWILIO_API_SID.value,
                TWILIO_API_SECRET.value,
                email,
                "Confirm Hack_NCState 2027 Registration",
                (
                    f"<p>Hi {safe_name},</p>"
                    "<p>We're so excited to have you join us at Hack_NCState 2027!</p>"
                    f'<p>Please use <a clicktracking=off href="{html.escape(confirm_link)}">this link</a> to confirm your email and complete your registration. This link will expire in 6 hours.</p>'
                    "<p>If you did not request this registration, you can safely ignore this email.</p>"
                    "<p>Hack_NCState Planning Committee</p>"
                ),
            )
        except Exception as exc:
            logging.exception("Failed in confirmation link / email send: %s", exc)
            # Clean up pending doc/file if link generation or SendGrid fails
            pending_ref.delete()
            if blob is not None:
                blob.delete()
            raise ApiError(
                502,
                "We couldn't send your confirmation email right now. Please try again.",
                code="email_send_failed",
            ) from exc

        return json_response(
            {"status": "pending_email_sent", "message": GENERIC_SENT_MESSAGE}
        )

    except Exception as exc:
        return api_error_response(exc)
