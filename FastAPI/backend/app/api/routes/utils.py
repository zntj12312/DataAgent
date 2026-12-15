from fastapi import APIRouter, Depends, Response
from pydantic.networks import EmailStr

from app.api.deps import get_current_active_superuser
from app.core.health import Readiness, check_readiness
from app.models import Message
from app.utils import generate_test_email, send_email

router = APIRouter(prefix="/utils", tags=["utils"])


@router.post(
    "/test-email/",
    dependencies=[Depends(get_current_active_superuser)],
    status_code=201,
)
def test_email(email_to: EmailStr) -> Message:
    """
    Test emails.
    """
    email_data = generate_test_email(email_to=email_to)
    send_email(
        email_to=email_to,
        subject=email_data.subject,
        html_content=email_data.html_content,
    )
    return Message(message="Test email sent")


@router.get("/health-check/")
async def health_check() -> bool:
    return True


@router.get("/readiness/", responses={503: {"model": Readiness}})
def readiness(response: Response) -> Readiness:
    result = check_readiness()
    if result.status == "unavailable":
        response.status_code = 503
    response.headers["Cache-Control"] = "no-store"
    return result
