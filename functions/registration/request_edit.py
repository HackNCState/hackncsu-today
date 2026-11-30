import html

from firebase_functions import https_fn, options
from firebase_admin import auth
from common import (
    TWILIO_API_SID,
    TWILIO_API_SECRET,
    TURNSTILE_SECRET_KEY,
    verify_turnstile,
    send_email,
    get_client_ip,
    is_organizer,
)
from registration.common import (
    assert_registration_open,
    require_post_json,
    api_error_response,
    is_already_registered,
    APP_BASE_URL,
    ApiError,
    json_response,
)
from pydantic import ValidationError
from registration.schemas import RequestEditLinkRequest

GENERIC_EDIT_LINK_SENT_MESSAGE = (
    "If a confirmed registration matches that email, "
    "we've sent a one-time sign-in link to edit your details. "
)


@https_fn.on_request(
    secrets=[TWILIO_API_SECRET, TURNSTILE_SECRET_KEY],
    cors=options.CorsOptions(
        cors_origins=[r"https://hackncstate\.org$", r"http://localhost:\d+$"],
        cors_methods=["POST"],
    ),
)
def requestEditLink(req: https_fn.Request) -> https_fn.Response:  # type: ignore[reportPrivateImportUsage]
    try:
        data = require_post_json(req)

        try:
            payload = RequestEditLinkRequest.model_validate(data)
        except ValidationError as exc:
            field_errors: dict[str, str] = {}
            for err in exc.errors():
                loc = err.get("loc")
                if loc:
                    key = str(loc[0])
                    field_errors.setdefault(key, err["msg"])
            raise ApiError(
                400,
                exc.errors()[0]["msg"],
                code="validation_error",
                field_errors=field_errors or None,
            ) from exc

        email = str(payload.email).strip().lower()
        if not is_organizer(email):
            assert_registration_open()

        verify_turnstile(
            payload.turnstileToken,
            TURNSTILE_SECRET_KEY.value,
            remote_ip=get_client_ip(req),
        )

        if is_already_registered(email) or is_organizer(email):
            edit_link = auth.generate_sign_in_with_email_link(
                email,
                auth.ActionCodeSettings(
                    url=f"{APP_BASE_URL.value}/register/edit",
                    handle_code_in_app=True,
                ),
            )
            try:
                send_email(
                    TWILIO_API_SID.value,
                    TWILIO_API_SECRET.value,
                    email,
                    "Edit your Hack_NCState 2027 registration",
                    (
                        "<p>Hi there,</p>"
                        "<p>We received a request to edit your Hack_NCState 2027 registration. "
                        f'Use <a clicktracking=off href="{html.escape(edit_link)}">this link</a> to sign in and review or update your information.</p>'
                        "<p>If you did not request this link, you can safely ignore this email.</p>"
                        "<p>Hack_NCState Planning Committee</p>"
                    ),
                )
            except Exception as exc:
                raise ApiError(
                    502,
                    "We couldn't send your edit link right now. Please try again.",
                    code="email_send_failed",
                ) from exc

        return json_response({"message": GENERIC_EDIT_LINK_SENT_MESSAGE})

    except Exception as exc:
        return api_error_response(exc)
