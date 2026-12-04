"""AgentOS API v1 — Authentication routes."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.app.auth.service import (
    AuthService,
    AuthenticatedUser,
    REGISTRATION_PASSWORD_MAX,
    REGISTRATION_PASSWORD_MESSAGE,
    REGISTRATION_PASSWORD_MIN,
    get_current_user,
    valid_registration_password,
)
from backend.app.config.settings import settings

auth_v1 = APIRouter(prefix="/auth", tags=["v1-auth"])


class LoginRequestV1(BaseModel):
    email: str = Field(..., min_length=1, max_length=254, description="Email address or username")
    password: str = Field(..., min_length=1, max_length=1024, description="User password")


def local_registration_enabled() -> bool:
    return settings.AUTH_ALLOW_REGISTRATION and settings.APP_ENV.lower() not in ('production', 'prod')


@auth_v1.get('/options')
def auth_options():
    return {'registration_enabled': local_registration_enabled()}


class RegistrationRequestV1(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=False)
    email: str = Field(min_length=3, max_length=254, pattern=r'^[^\s@]+@[^\s@]+\.[^\s@]+$')
    username: str = Field(min_length=3, max_length=60, pattern=r'^\S(?:.*\S)?$')
    password: str = Field(min_length=REGISTRATION_PASSWORD_MIN, max_length=REGISTRATION_PASSWORD_MAX)

    @field_validator('password')
    @classmethod
    def validate_registration_password(cls, value: str) -> str:
        if not valid_registration_password(value):
            raise ValueError(REGISTRATION_PASSWORD_MESSAGE)
        return value


@auth_v1.post('/register', status_code=201)
def register_v1(req: RegistrationRequestV1):
    if not local_registration_enabled():
        raise HTTPException(status_code=404, detail='Registration is unavailable')
    if not AuthService.register_local_account(req.email, req.username, req.password):
        raise HTTPException(status_code=400, detail='Unable to create an account with these details')
    return {'message': 'Account created. Sign in to continue.'}


class LoginResponseV1(BaseModel):
    token: str
    user_id: str
    username: str
    email: str
    role: str
    message: str = "Authentication successful"


class UserProfileResponseV1(BaseModel):
    user_id: str
    username: str
    email: Optional[str] = None
    role: str
    is_authenticated: bool = True


@auth_v1.post("/login", response_model=LoginResponseV1)
def login_v1(req: LoginRequestV1):
    """Authenticate user with email and password, returning session token."""
    res = AuthService.authenticate_credentials(req.email, req.password)
    if not res:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )
    user, token = res
    return LoginResponseV1(
        token=token,
        user_id=user.user_id,
        username=user.username,
        email=user.email or req.email,
        role=user.role.value if hasattr(user.role, "value") else str(user.role),
    )


@auth_v1.get("/me", response_model=UserProfileResponseV1)
def get_current_user_profile(user: AuthenticatedUser = Depends(get_current_user)):
    """Return currently authenticated user identity and resolved RBAC role."""
    return UserProfileResponseV1(
        user_id=user.user_id,
        username=user.username,
        email=user.email or f"{user.username}@agentos.local",
        role=user.role.value if hasattr(user.role, "value") else str(user.role),
        is_authenticated=True,
    )


@auth_v1.post("/logout")
def logout_v1(request: Request, user: AuthenticatedUser = Depends(get_current_user)):
    """Terminate current user session."""
    token = request.headers.get('x-api-key') or request.headers.get('authorization', '').removeprefix('Bearer ')
    if token:
        AuthService.revoke_token(token)
    return {"message": "Session terminated successfully"}
