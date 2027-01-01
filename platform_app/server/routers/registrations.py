from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks
from pydantic import BaseModel, Field, field_validator
from typing import Annotated
from platform_app.server.routers.auth import get_current_user
from platform_app.server.services.db import (
    create_registration, list_registrations, get_registration_by_id,
    async_session, Registration, get_user_by_github_id,
)
from platform_app.server.services.auth_service import encrypt_token, decrypt_token
from platform_app.server.services.github_service import user_administers_repo

router = APIRouter()


class RegistrationCreate(BaseModel):
    owner: str = Field(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
    repo: str = Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")

    @field_validator("repo")
    @classmethod
    def not_a_path_segment(cls, value: str) -> str:
        if value in (".", ".."):
            raise ValueError("invalid repository name")
        return value


@router.get("/")
async def get_my_registrations(current_user: Annotated[dict, Depends(get_current_user)]):
    user_id = current_user["github_id"]
    regs = await list_registrations(user_id)
    return [{
        "id": r.id,
        "owner": r.owner,
        "repo": r.repo,
        "is_active": r.is_active,
        "last_synced_at": r.last_synced_at,
        "sync_error": r.sync_error,
        "created_at": r.created_at,
    } for r in regs]


@router.post("/")
async def create_new_registration(
    req: RegistrationCreate, 
    background_tasks: BackgroundTasks, 
    current_user: Annotated[dict, Depends(get_current_user)]
):
    user_id = current_user["github_id"]

    # Get user's encrypted token from DB
    user = await get_user_by_github_id(user_id)
    if not user or not user.encrypted_token:
        raise HTTPException(status_code=401, detail="No GitHub token stored. Please re-authenticate.")

    # Re-encrypt with the user's token for this registration
    token = decrypt_token(user.encrypted_token)
    # Connecting a repo lets SafeLane act on it, so GitHub must confirm the user administers it.
    if not await user_administers_repo(token, req.owner, req.repo):
        raise HTTPException(status_code=403, detail="You need admin access to this repository on GitHub.")

    for existing in await list_registrations(user_id):
        if (existing.owner.lower(), existing.repo.lower()) == (req.owner.lower(), req.repo.lower()):
            return {"id": existing.id, "status": "exists"}

    encrypted = encrypt_token(token)

    reg = await create_registration(
        user_id=user_id,
        owner=req.owner,
        repo=req.repo,
        encrypted_token=encrypted,
    )
    from platform_app.server.services import sync_service
    background_tasks.add_task(sync_service.sync_repository, reg.id)
    return {"id": reg.id, "status": "created"}


from platform_app.server.services import sync_service

@router.post("/{reg_id}/enable")
async def enable_registration(reg_id: int, background_tasks: BackgroundTasks, current_user: Annotated[dict, Depends(get_current_user)]):
    user_id = current_user["github_id"]
    async with async_session() as session:
        from sqlalchemy import select
        result = await session.execute(
            select(Registration).where(Registration.id == reg_id, Registration.user_id == user_id)
        )
        reg = result.scalars().first()
        if not reg:
            raise HTTPException(status_code=404, detail="Registration not found")
        reg.is_active = True
        await session.commit()
        
        # Trigger background sync of PRs on connect
        background_tasks.add_task(sync_service.sync_repository, reg_id)
        
        return {"status": "enabled"}


@router.post("/{reg_id}/disable")
async def disable_registration(reg_id: int, current_user: Annotated[dict, Depends(get_current_user)]):
    user_id = current_user["github_id"]
    async with async_session() as session:
        from sqlalchemy import select
        result = await session.execute(
            select(Registration).where(Registration.id == reg_id, Registration.user_id == user_id)
        )
        reg = result.scalars().first()
        if not reg:
            raise HTTPException(status_code=404, detail="Registration not found")
        reg.is_active = False
        await session.commit()
        return {"status": "disabled"}


