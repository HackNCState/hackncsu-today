from firebase_functions import https_fn, options
from firebase_admin import firestore
from registration.common import (
    api_error_response,
    verify_bearer_token,
    serialize_registration_record,
)

from functions.common import ApiError
from registration.common import json_response


@https_fn.on_request(
    cors=options.CorsOptions(
        cors_origins=[r"https://hackncstate\.org$", r"http://localhost:\d+$"],
        cors_methods=["GET"],
    ),
)
def getRegistration(req: https_fn.Request) -> https_fn.Response:  # type: ignore[reportPrivateImportUsage]
    try:
        if req.method != "GET":
            raise ApiError(405, "Method not allowed.", code="method_not_allowed")

        uid, _ = verify_bearer_token(req)

        db = firestore.client()
        user_snap = db.collection("users").document(uid).get()
        if not user_snap.exists:
            raise ApiError(
                404,
                "No registration found for this account.",
                code="registration_not_found",
            )

        record = serialize_registration_record(uid, user_snap.to_dict() or {})
        return json_response(record)

    except Exception as exc:
        return api_error_response(exc)
