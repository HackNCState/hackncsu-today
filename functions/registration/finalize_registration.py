from datetime import datetime, timezone, timedelta
import html
import logging

from firebase_functions import https_fn, options
from firebase_admin import firestore, auth, storage
from typing import Any
from registration.common import (
    require_post_json,
    api_error_response,
    verify_bearer_token,
    delete_pending_resume_best_effort,
    serialize_registration_record,
)
from pydantic import ValidationError

from common import (
    TWILIO_API_SID,
    TWILIO_API_SECRET,
    send_email,
    ApiError,
)
from registration.common import (
    assert_registration_open,
    json_response,
    APP_BASE_URL,
)
from registration.schemas import FinalizeRegistrationRequest


@https_fn.on_request(
    secrets=[TWILIO_API_SECRET],
    cors=options.CorsOptions(
        cors_origins=[r"https://hackncstate\.org$", r"http://localhost:\d+$"],
        cors_methods=["POST"],
    ),
)
def finalizeRegistration(req: https_fn.Request) -> https_fn.Response:  # type: ignore[reportPrivateImportUsage]
    try:
        data = require_post_json(req)
        assert_registration_open()

        try:
            payload = FinalizeRegistrationRequest.model_validate(data)
        except ValidationError as exc:
            raise ApiError(
                400,
                "Invalid confirmation request.",
                code="validation_error",
                field_errors={"pendingId": exc.errors()[0]["msg"]},
            ) from exc

        uid, token_email = verify_bearer_token(req)
        pending_id = payload.pendingId

        db = firestore.client()
        user_ref = db.collection("users").document(uid)
        pending_ref = db.collection("pendingRegistrations").document(pending_id)

        # idempotency check (handles page refreshes / double clicks)
        existing_user_snap = user_ref.get()
        pending_snap = pending_ref.get()

        if existing_user_snap.exists:
            # in case they submitted a pending registration for the same email, clean it up
            # (24h will take care of it most of the time but you know people..)
            if pending_snap.exists:
                pending_data = pending_snap.to_dict() or {}
                if str(pending_data.get("email", "")).strip().lower() == token_email:
                    pending_ref.delete()
                    pending_resume = str(
                        (pending_data.get("registration") or {}).get("resumePath", "")
                    )
                    delete_pending_resume_best_effort(pending_id, pending_resume)

            record = serialize_registration_record(
                uid, existing_user_snap.to_dict() or {}
            )
            return json_response(
                {
                    "status": "already_registered",
                    "message": (
                        "Your spot for Hack_NCState 2027 (February 6–7, 2027) is already "
                        "confirmed!"
                    ),
                    "registration": record,
                }
            )

        # validate pending registration existence, TTL, and email match
        if not pending_snap.exists:
            raise ApiError(
                404,
                "This confirmation link is invalid or has already been used.",
                code="pending_not_found",
            )

        pending_data = pending_snap.to_dict() or {}
        pending_email = str(pending_data.get("email", "")).strip().lower()
        reg_data = dict(pending_data.get("registration") or {})
        pending_resume_path = str(reg_data.get("resumePath") or "")

        now = datetime.now(timezone.utc)
        expires_at = pending_data.get("expiresAt")
        if isinstance(expires_at, datetime):
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if expires_at <= now:
                pending_ref.delete()
                delete_pending_resume_best_effort(pending_id, pending_resume_path)
                raise ApiError(
                    410,
                    "This confirmation link has expired. Please submit your registration again.",
                    code="pending_expired",
                )

        if pending_email != token_email:
            raise ApiError(
                403,
                "The signed-in email does not match this pending registration.",
                code="email_mismatch",
            )

        # copy resume PDF from pending-resumes/ -> resumes/{uid}/resume.pdf (if present)
        expected_pending_path = f"pending-resumes/{pending_id}/resume.pdf"
        final_resume_path = f"resumes/{uid}/resume.pdf"

        if (
            reg_data.get("resumeConsent")
            and pending_resume_path == expected_pending_path
        ):
            bucket = storage.bucket()
            src_blob = bucket.blob(expected_pending_path)
            if src_blob.exists():
                bucket.copy_blob(src_blob, bucket, final_resume_path)
                reg_data["resumePath"] = final_resume_path
            elif bucket.blob(final_resume_path).exists():
                reg_data["resumePath"] = final_resume_path
            else:
                reg_data["resumePath"] = ""
        else:
            reg_data["resumePath"] = ""

        # atomically write users/{uid} and delete pendingRegistrations/{pendingId}
        now_iso = now.isoformat()
        new_record: dict[str, Any] = {
            "uid": uid,
            "status": "registered",
            "registration": reg_data,
            "createdAt": now_iso,
            "updatedAt": now_iso,
        }

        @firestore.transactional  # type: ignore[reportAttributeAccessIssue]
        def finalize_tx(
            transaction: firestore.Transaction,  # type: ignore[reportPrivateImportUsage]
        ) -> tuple[str, dict[str, Any]]:
            # Firestore requires all reads before any writes
            tx_user_snap = user_ref.get(transaction=transaction)
            tx_pending_snap = pending_ref.get(transaction=transaction)

            if tx_user_snap.exists:
                if tx_pending_snap.exists:
                    transaction.delete(pending_ref)
                existing = serialize_registration_record(
                    uid, tx_user_snap.to_dict() or {}
                )
                return "already_registered", existing

            if not tx_pending_snap.exists:
                raise ApiError(
                    404,
                    "This confirmation link is invalid or has already been used.",
                    code="pending_not_found",
                )

            transaction.set(user_ref, new_record)
            transaction.delete(pending_ref)
            return "registered", new_record

        tx = db.transaction()
        final_status, final_record = finalize_tx(tx)

        # 5. best-effort cleanup & confirmation email (never fail after DB commit)
        delete_pending_resume_best_effort(pending_id, pending_resume_path)

        if final_status == "registered":
            safe_name = html.escape(str(reg_data.get("firstName", "there")))
            edit_url = f"{APP_BASE_URL.value}/register/edit"
            try:
                send_email(  # TODO: format/style HTML template later
                    TWILIO_API_SID.value,
                    TWILIO_API_SECRET.value,
                    token_email,
                    "You're Registered for Hack_NCState 2027!",
                    (
                        f"<p>Hi {safe_name},</p>"
                        "<p>Your registration for <strong>Hack_NCState 2027</strong> "
                        "(February 6–7, 2027) is confirmed! "
                        "We'll send a follow-up email a few weeks before the event to "
                        "confirm your attendance.</p>"
                        f"<p>In the meantime, if you need to update any details (dietary restrictions, etc.), feel free to "
                        f'<a clicktracking=off href="{html.escape(edit_url)}">edit your registration</a> at any time up until the event. '
                        "Please note that some details cannot be changed.</p>"
                        "<p>If you have any questions or need to have a restricted field changed, please contact us at "
                        '<a href="mailto:hackncstate@ncsu.edu">hackncstate@ncsu.edu</a>.</p>'
                        "<p>We look forward to seeing you at Hack_NCState 2027!</p>"
                        "<p>Hack_NCState Planning Committee</p>"
                    ),
                )
            except Exception:
                logging.exception(
                    "Failed to send registration confirmation email to %s", token_email
                )

            return json_response(
                {
                    "status": "registered",
                    "message": (
                        "Your spot for Hack_NCState 2027 (February 6–7, 2027) is confirmed. "
                        "We've sent a confirmation email with a link to review or update your details."
                    ),
                    "registration": final_record,
                }
            )

        return json_response(
            {
                "status": "already_registered",
                "message": (
                    "Your spot for Hack_NCState 2027 (February 6–7, 2027) is already confirmed!"
                ),
                "registration": final_record,
            }
        )

    except Exception as exc:
        return api_error_response(exc)
