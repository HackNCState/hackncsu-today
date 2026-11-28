from datetime import datetime, timezone, timedelta
import html
import uuid

from firebase_functions import https_fn, options
from firebase_functions.params import SecretParam
from firebase_admin import firestore, auth, storage
from typing import Any

from pydantic import ValidationError

from functions.common import SENDGRID_API_KEY, TURNSTILE_SECRET_KEY, get_client_ip, verify_turnstile, send_email, ApiError
from registration.common import assert_registration_open, json_response, is_already_registered, APP_BASE_URL, GENERIC_SENT_MESSAGE, decode_resume_pdf, PENDING_TTL_HOURS
from schemas import SubmitPendingPayload


def validate_registration_data(data: dict[str, Any]) -> SubmitPendingPayload:
    try:
        return SubmitPendingPayload.model_validate(data)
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
    secrets=[SENDGRID_API_KEY, TURNSTILE_SECRET_KEY],
    cors=options.CorsOptions(
        cors_origins=[r"https://hackncstate\.org$", r"http://localhost:\d+$"],
        cors_methods=["POST"],
    ),
)
def submitPendingRegistration(req: https_fn.Request) -> https_fn.Response: # type: ignore[reportPrivateImportUsage]
    if req.method != "POST":
        return json_response(
            {"message": "Method not allowed.", "code": "method_not_allowed"}, status=405
        )

    try:
        data = req.get_json(silent=True)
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
        sendgrid_key = SENDGRID_API_KEY.value
        reg_data = payload.registration.model_dump()
        email = payload.registration.email
        safe_name = html.escape(payload.registration.firstName)

        # duplicate email check, if already registered, send a link to edit registration
        if is_already_registered(email):
            edit_link = auth.generate_sign_in_with_email_link(
                email,
                auth.ActionCodeSettings(
                    url=f"{APP_BASE_URL}/register/edit",
                    handle_code_in_app=True,
                ),
            )

            send_email(
                sendgrid_key,
                email,
                "Edit your Hack_NCState 2027 registration",
                (
                    f"<p>Hi {safe_name},</p>"
                    "<p>We received a registration request for this email, which is already "
                    "registered for Hack_NCState 2027.</p>"
                    f'<p><a href="{html.escape(edit_link)}">Click here to review or edit your registration</a></p>'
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

        reg_data["resumePath"] = resume_path # TODO: on registration complete, move the resume to the final storage location and update the path accordingly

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
                    url=f"{APP_BASE_URL}/register/confirm?pendingId={pending_id}",
                    handle_code_in_app=True,
                ),
            )
            send_email( # TODO: make email template nicer and include more info if needed
                sendgrid_key,
                email,
                "Confirm your email to finish registering for Hack_NCState 2027",
                (
                    f"<p>Hi {safe_name},</p>"
                    "<p>Click the link below to confirm your email and complete your "
                    "Hack_NCState 2027 registration:</p>"
                    f'<p><a href="{html.escape(confirm_link)}">Confirm Email &amp; Finish Registering</a></p>'
                ),
            )
        except Exception as exc:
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

    except ApiError as err:
        body: dict[str, Any] = {"message": err.message}

        if err.code:
            body["code"] = err.code
        if err.field_errors:
            body["fieldErrors"] = err.field_errors

        return json_response(body, status=err.status)
    except Exception as exc:
        return json_response({"message": str(exc)}, status=500)


@https_fn.on_call(secrets=[SENDGRID_API_KEY])
def confirm_registration(request: https_fn.CallableRequest) -> dict[str, Any]:
    sendgrid_key = SENDGRID_API_KEY.value

    pass


@https_fn.on_call(secrets=[SENDGRID_API_KEY, TURNSTILE_SECRET_KEY])
def request_edit_link(request: https_fn.CallableRequest) -> dict[str, Any]:
    pass


@https_fn.on_call()
def update_registration(request: https_fn.CallableRequest) -> dict[str, Any]:
    pass
