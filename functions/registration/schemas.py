import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

LevelOfStudy = Literal[
    "Less than Secondary / High School",
    "Secondary / High School",
    "Undergraduate University (freshman, sophomore, community college or similar)",
    "Undergraduate University (above sophomore or 3+ years)",
    "Graduate University",
    "Code School / Bootcamp",
    "Other Vocational / Trade Program or Apprenticeship",
    "Post Doctorate",
    "Other",
    "I'm not currently a student",
    "Prefer not to answer",
]

Major = Literal[
    "Computer science, computer engineering, or software engineering",
    "Another engineering discipline (such as civil, electrical, mechanical, etc.)",
    "Information systems, information technology, or system administration",
    "A natural science (such as biology, chemistry, physics, etc.)",
    "Mathematics or statistics",
    "Web development or web design",
    "Business discipline (such as accounting, finance, marketing, etc.)",
    "Humanities discipline (such as literature, history, philosophy, etc.)",
    "Social science (such as anthropology, psychology, political science, etc.)",
    "Fine arts or performing arts (such as graphic design, music, studio art, etc.)",
    "Health science (such as nursing, pharmacy, radiology, etc.)",
    "Other (please specify)",
    "Undecided / No Declared Major",
    "My school does not offer majors / primary areas of study",
    "Prefer not to answer",
]

DietaryRestriction = Literal["Vegetarian", "Vegan", "Halal", "Kosher", "Jain", "Other"]
FoodAllergy = Literal[
    "Peanuts",
    "Tree Nuts",
    "Milk / Dairy",
    "Eggs",
    "Wheat / Gluten",
    "Soy",
    "Fish",
    "Shellfish",
    "Sesame",
    "Other",
]
TShirtSize = Literal["XS", "Small", "Medium", "Large", "XL", "XXL", "XXXL"]
HeardAboutOption = Literal[
    "Instagram",
    "LinkedIn",
    "Discord",
    "Physical Flyer",
    "Word of Mouth",
    "Hack_NCState Participant Interest Form",
    "NC State Newsletter",
    "Non-NC State Newsletter",
    "Other",
]

class RegistrationSubmission(BaseModel):
    firstName: str = Field(min_length=1, max_length=100)
    lastName: str = Field(min_length=1, max_length=100)
    age: int = Field(ge=18, le=120)
    email: EmailStr
    phoneNumber: str = Field(min_length=1, max_length=30)
    country: str = Field(pattern=r"^[A-Z]{2}$")

    school: str = Field(min_length=1, max_length=200)
    schoolOther: str = Field(default="", max_length=200)
    levelOfStudy: LevelOfStudy
    major: Major
    majorOther: str = Field(default="", max_length=150)

    tshirtSize: TShirtSize
    dietaryRestrictions: list[DietaryRestriction] = Field(default_factory=list)
    dietaryOther: str = Field(default="", max_length=200)
    foodAllergies: list[FoodAllergy] = Field(default_factory=list)
    foodAllergiesOther: str = Field(default="", max_length=200)

    mlhCodeOfConduct: Literal[True]
    mlhTermsAndPrivacy: Literal[True]
    mlhMarketingOptIn: bool = False
    photoConsent: bool = False
    linkedinConsent: bool = False
    linkedinUrl: str = Field(default="", max_length=300)
    resumeConsent: bool = False
    resumePath: str = Field(default="", max_length=300)
    smsOptIn: bool = False
    heardAbout: list[HeardAboutOption] = Field(min_length=1)
    heardAboutOther: str = Field(default="", max_length=200)
    accuracyConfirmed: Literal[True]

    @field_validator("*", mode="before")
    @classmethod
    def strip_strings(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("email")
    @classmethod
    def normalize_email(cls, v: EmailStr) -> str:
        return str(v).strip().lower()

    @field_validator("phoneNumber")
    @classmethod
    def check_phone(cls, v: str) -> str:
        digits = re.sub(r"\D", "", v)
        if not (10 <= len(digits) <= 15) or not re.match(r"^[+\d\s().-]+$", v):
            raise ValueError("Please enter a valid phone number.")
        return v

    @model_validator(mode="after")
    def check_conditionals(self):
        if self.school == "Other" and not self.schoolOther:
            raise ValueError("Please enter your school name.")
        if self.major == "Other (please specify)" and not self.majorOther:
            raise ValueError("Please specify your major.")
        if "Other" in self.dietaryRestrictions and not self.dietaryOther:
            raise ValueError("Please specify your other dietary restrictions.")
        if "Other" in self.foodAllergies and not self.foodAllergiesOther:
            raise ValueError("Please specify your other food allergies.")
        if self.linkedinConsent and not re.match(
            r"^https?://\S+", self.linkedinUrl, re.I
        ):
            raise ValueError("Please provide a valid LinkedIn URL.")
        if "Other" in self.heardAbout and not self.heardAboutOther:
            raise ValueError("Please specify how you heard about Hack_NCState 2027.")
        return self

LOCKED_REGISTRATION_FIELDS = frozenset(
    {
        "firstName",
        "lastName",
        "age",
        "email",
        "school",
        "schoolOther",
        "tshirtSize",
        "mlhCodeOfConduct",
        "mlhTermsAndPrivacy",
        "accuracyConfirmed",
    }
)

EDITABLE_REGISTRATION_FIELDS = (
    frozenset(RegistrationSubmission.model_fields) - LOCKED_REGISTRATION_FIELDS
)

class SubmitPendingRequest(BaseModel):
    turnstileToken: str = Field(min_length=1)
    registration: RegistrationSubmission
    resumePdfBase64: str | None = None

    # probably should add validators one day. but that day is not today..

class FinalizeRegistrationRequest(BaseModel):
    pendingId: str

    @field_validator("pendingId")
    @classmethod
    def validate_pending_id(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Missing registration reference.")
        return cleaned


class RequestEditLinkRequest(BaseModel):
    email: EmailStr
    turnstileToken: str

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("Please enter a valid email address.")
        return v.strip().lower()

    @field_validator("turnstileToken")
    @classmethod
    def validate_turnstile_token(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Please complete the verification check.")
        return cleaned


class AdminUpdateRegistrationRequest(BaseModel):
    targetUid: str
    status: Literal["registered", "checked_in"] | None = None
    registration: dict[str, Any]
    resumePdfBase64: str | None = Field(default=None, max_length=7_000_000)

    @field_validator("targetUid")
    @classmethod
    def validate_target_uid(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Missing target user ID.")
        return cleaned


class AdminDeleteRegistrationRequest(BaseModel):
    targetUid: str

    @field_validator("targetUid")
    @classmethod
    def validate_target_uid(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned or "/" in cleaned or ".." in cleaned:
            raise ValueError("Invalid target user ID.")
        return cleaned
