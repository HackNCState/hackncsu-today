"""
This file has a bunch of endpoints rather than just one. It's all for admin management of registrations from the landing page.
Dashboard will prob just give them perms to edit directly through client API.
"""

from datetime import datetime, timezone
import re

from firebase_functions import https_fn, options
from pydantic_core import ValidationError
from firebase_admin import auth, storage
from base64 import b64decode
from registration.common import (
    api_error_response,
    ApiError,
    delete_user_resume_best_effort,
    json_response,
    require_post_json,
    verify_organizer,
    serialize_registration_record,
)
from firebase_admin import firestore
from typing import Any

from registration.schemas import (
    AdminDeleteRegistrationRequest,
    AdminUpdateRegistrationRequest,
    RegistrationSubmission,
)
from registration.submit_pending import validate_registration_data


@https_fn.on_request(
    cors=options.CorsOptions(
        cors_origins=[r"https://hackncstate\.org$", r"http://localhost:\d+$"],
        cors_methods=["GET"],
    ),
)
def adminListRegistrations(req: https_fn.Request) -> https_fn.Response:  # type: ignore[reportPrivateImportUsage]
    try:
        if req.method != "GET":
            raise ApiError(405, "Method not allowed.", code="method_not_allowed")

        _, _ = verify_organizer(req)

        db = firestore.client()
        registrations: list[dict[str, Any]] = []

        for snap in db.collection("users").stream():
            raw = snap.to_dict() or {}
            # Skip any non-registration user documents (e.g. dashboard-only profiles)
            if not isinstance(raw.get("registration"), dict):
                continue
            registrations.append(serialize_registration_record(snap.id, raw))

        registrations.sort(key=lambda r: r.get("createdAt", ""), reverse=True)

        return json_response(
            {
                "registrations": registrations,
                "total": len(registrations),
            }
        )

    except Exception as exc:
        return api_error_response(exc)


@https_fn.on_request(
    cors=options.CorsOptions(
        cors_origins=[r"https://hackncstate\.org$", r"http://localhost:\d+$"],
        cors_methods=["POST"],
    ),
)
def adminUpdateRegistration(req: https_fn.Request) -> https_fn.Response:  # type: ignore[reportPrivateImportUsage]
    try:
        data = require_post_json(req)
        _, organizer_email = verify_organizer(req)

        try:
            payload = AdminUpdateRegistrationRequest.model_validate(data)
        except ValidationError as exc:
            raise ApiError(
                400,
                exc.errors()[0]["msg"],
                code="validation_error",
            ) from exc

        target_uid = payload.targetUid
        db = firestore.client()
        user_ref = db.collection("users").document(target_uid)
        user_snap = user_ref.get()

        if not user_snap.exists:
            raise ApiError(
                404,
                "Registration record not found.",
                code="registration_not_found",
            )

        existing_doc = user_snap.to_dict() or {}
        existing_reg = dict(existing_doc.get("registration") or {})
        if not existing_reg:
            raise ApiError(
                404,
                "Registration record not found.",
                code="registration_not_found",
            )

        validated = RegistrationSubmission.model_validate(payload.registration)
        reg_data = validated.model_dump()

        # Keep Firebase Auth email in sync if an organizer edits the hacker's email
        old_email = str(existing_reg.get("email", "")).strip().lower()
        new_email = str(reg_data["email"]).strip().lower()
        if new_email != old_email:
            try:
                auth.update_user(target_uid, email=new_email)
            except auth.EmailAlreadyExistsError as exc:
                raise ApiError(
                    409,
                    "Another account already uses that email address.",
                    code="email_in_use",
                    field_errors={
                        "email": "Another account already uses that email address."
                    },
                ) from exc

        # Handle resume replacement, retention, or removal for target_uid
        allowed_resume_path = f"resumes/{target_uid}/resume.pdf"
        if reg_data["resumeConsent"]:
            if payload.resumePdfBase64:
                pdf_bytes = b64decode(payload.resumePdfBase64)
                storage.bucket().blob(allowed_resume_path).upload_from_string(
                    pdf_bytes, content_type="application/pdf"
                )
                reg_data["resumePath"] = allowed_resume_path
            else:
                if reg_data["resumePath"] not in ("", allowed_resume_path):
                    raise ApiError(
                        400,
                        "Invalid resume file reference.",
                        code="invalid_resume_path",
                        field_errors={"resumePath": "Invalid resume file reference."},
                    )
                if (
                    reg_data["resumePath"] == allowed_resume_path
                    and not storage.bucket().blob(allowed_resume_path).exists()
                ):
                    reg_data["resumePath"] = ""
        else:
            reg_data["resumePath"] = ""
            if existing_reg.get("resumePath"):
                delete_user_resume_best_effort(target_uid)

        next_status = payload.status or existing_doc.get("status", "registered")
        updated_at = datetime.now(timezone.utc).isoformat()

        user_ref.update(
            {
                "status": next_status,
                "registration": reg_data,
                "updatedAt": updated_at,
                "updatedBy": organizer_email,
            }
        )

        updated_doc = {
            **existing_doc,
            "uid": target_uid,
            "status": next_status,
            "registration": reg_data,
            "updatedAt": updated_at,
        }
        return json_response(serialize_registration_record(target_uid, updated_doc))

    except Exception as exc:
        return api_error_response(exc)


def safe_filename_part(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", value.strip())
    return cleaned.strip("_") or "hacker"


@https_fn.on_request(
    cors=options.CorsOptions(
        cors_origins=[r"https://hackncstate\.org$", r"http://localhost:\d+$"],
        cors_methods=["GET"],
    ),
)
def adminGetResume(req: https_fn.Request) -> https_fn.Response:  # type: ignore[reportPrivateImportUsage]
    try:
        if req.method != "GET":
            raise ApiError(405, "Method not allowed.", code="method_not_allowed")

        _, _ = verify_organizer(req)

        target_uid = str(req.args.get("uid", "")).strip()
        if not target_uid or "/" in target_uid or ".." in target_uid:
            raise ApiError(400, "Invalid user ID.", code="invalid_uid")

        resume_path = f"resumes/{target_uid}/resume.pdf"
        blob = storage.bucket().blob(resume_path)
        if not blob.exists():
            raise ApiError(
                404,
                "No resume PDF found for this registrant.",
                code="resume_not_found",
            )

        # Optional: use attendee name for a clean download filename
        filename = f"resume_{safe_filename_part(target_uid)}.pdf"
        user_snap = firestore.client().collection("users").document(target_uid).get()
        if user_snap.exists:
            reg = (user_snap.to_dict() or {}).get("registration") or {}
            first = safe_filename_part(str(reg.get("firstName", "")))
            last = safe_filename_part(str(reg.get("lastName", "")))
            if first or last:
                filename = f"{first}_{last}_Resume.pdf".strip("_")

        pdf_bytes = blob.download_as_bytes()
        return https_fn.Response(  # type: ignore[reportPrivateImportUsage]
            pdf_bytes,
            status=200,
            content_type="application/pdf",
            headers={
                "Cache-Control": "private, no-store, no-cache, max-age=0, must-revalidate",
                "Vary": "Origin, Authorization",
            },
        )

    except Exception as exc:
        return api_error_response(exc)


@https_fn.on_request(
    cors=options.CorsOptions(
        cors_origins=[r"https://hackncstate\.org$", r"http://localhost:\d+$"],
        cors_methods=["POST"],
    ),
)
def adminDeleteRegistration(req: https_fn.Request) -> https_fn.Response:  # type: ignore[reportPrivateImportUsage]
    try:
        data = require_post_json(req)
        organizer_uid, _ = verify_organizer(req)

        try:
            payload = AdminDeleteRegistrationRequest.model_validate(data)
        except ValidationError as exc:
            raise ApiError(
                400,
                exc.errors()[0]["msg"],
                code="validation_error",
            ) from exc

        target_uid = payload.targetUid
        if target_uid == organizer_uid:
            raise ApiError(
                400,
                "You cannot delete your own organizer session.",
                code="cannot_delete_self",
            )

        db = firestore.client()
        user_ref = db.collection("users").document(target_uid)
        user_snap = user_ref.get()
        if not user_snap.exists:
            raise ApiError(
                404,
                "Registration record not found.",
                code="registration_not_found",
            )

        delete_user_resume_best_effort(target_uid)
        user_ref.delete()

        try:
            auth.delete_user(target_uid)
        except auth.UserNotFoundError:
            pass

        return json_response(
            {
                "deleted": True,
                "uid": target_uid,
                "message": "Registration deleted.",
            }
        )

    except Exception as exc:
        return api_error_response(exc)
