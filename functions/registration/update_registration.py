from datetime import datetime, timezone, timedelta
import html
import logging

from firebase_functions import https_fn, options
from firebase_admin import firestore, auth, storage
from typing import Any
from registration.common import (
    delete_user_resume_best_effort,
    require_post_json,
    api_error_response,
    verify_bearer_token,
    delete_pending_resume_best_effort,
    serialize_registration_record,
)
from pydantic import ValidationError

from functions.common import (
    SENDGRID_API_KEY,
    send_email,
    ApiError,
)
from registration.common import (
    assert_registration_open,
    json_response,
    APP_BASE_URL,
)
from schemas import RegistrationSubmission, LOCKED_REGISTRATION_FIELDS, EDITABLE_REGISTRATION_FIELDS

@https_fn.on_request(
    cors=options.CorsOptions(
        cors_origins=[r"https://hackncstate\.org$", r"http://localhost:\d+$"],
        cors_methods=["POST"],
    ),
)
def updateRegistration(req: https_fn.Request) -> https_fn.Response:  # type: ignore[reportPrivateImportUsage]
    try:
        data = require_post_json(req)
        assert_registration_open()

        uid, _ = verify_bearer_token(req)

        db = firestore.client()
        user_ref = db.collection("users").document(uid)
        user_snap = user_ref.get()
        if not user_snap.exists:
            raise ApiError(
                404,
                "No registration found for this account.",
                code="registration_not_found",
            )

        existing_doc = user_snap.to_dict() or {}
        existing_reg = dict(existing_doc.get("registration") or {})

        # Reject unknown keys and any modified locked fields
        unknown_fields = set(data) - set(RegistrationSubmission.model_fields)
        if unknown_fields:
            raise ApiError(
                400,
                f"Unknown registration fields: {', '.join(sorted(unknown_fields))}.",
                code="unknown_fields",
            )

        modified_locked = [
            field
            for field in LOCKED_REGISTRATION_FIELDS
            if field in data and data[field] != existing_reg.get(field)
        ]
        if modified_locked:
            raise ApiError(
                400,
                "Locked registration fields cannot be changed after confirmation. Contact Hack_NCState organizers for assistance.",
                code="locked_fields_immutable",
                field_errors={
                    field: "This field cannot be changed after confirmation."
                    for field in modified_locked
                },
            )

        # Merge only editable fields onto the existing record, then validate with RegistrationSubmission
        editable_updates = {
            k: v for k, v in data.items() if k in EDITABLE_REGISTRATION_FIELDS
        }
        candidate = {**existing_reg, **editable_updates}

        try:
            validated = RegistrationSubmission.model_validate(candidate)
        except ValidationError as exc:
            field_errors: dict[str, str] = {}
            for err in exc.errors():
                loc = err.get("loc")
                if loc:
                    field_errors.setdefault(str(loc[0]), err["msg"])
            raise ApiError(
                400,
                exc.errors()[0]["msg"],
                code="validation_error",
                field_errors=field_errors or None,
            ) from exc

        merged_registration = validated.model_dump()

        # Restrict resumePath to this user's own resume object
        allowed_resume_path = f"resumes/{uid}/resume.pdf"
        if merged_registration["resumeConsent"]:
            if merged_registration["resumePath"] not in ("", allowed_resume_path):
                raise ApiError(
                    400,
                    "Invalid resume file reference.",
                    code="invalid_resume_path",
                    field_errors={"resumePath": "Invalid resume file reference."},
                )
            if (
                merged_registration["resumePath"] == allowed_resume_path
                and not storage.bucket().blob(allowed_resume_path).exists()
            ):
                merged_registration["resumePath"] = ""
        else:
            merged_registration["resumePath"] = ""
            if existing_reg.get("resumePath"):
                delete_user_resume_best_effort(uid)

        updated_at = datetime.now(timezone.utc).isoformat()
        user_ref.update(
            {
                "registration": merged_registration,
                "updatedAt": updated_at,
            }
        )

        updated_doc = {
            **existing_doc,
            "uid": uid,
            "registration": merged_registration,
            "updatedAt": updated_at,
        }
        return json_response(serialize_registration_record(uid, updated_doc))

    except Exception as exc:
        return api_error_response(exc)
