from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import get_token_claims, hash_password, require_active_subject
from phone_utils import phone_lookup_candidates
from rate_limit import enforce_rate_limit
from supabase_store import AdminUser, AppUser, AppUserTraveler, SupabaseStore, utcnow

LOGGER = logging.getLogger("uvicorn.error")

# Persist only known account states. Free-text values silently break
# downstream logic (e.g. _is_row_active only treats "active" as live).
_ALLOWED_ACCOUNT_STATUSES = {"active", "blocked", "suspended", "deleted"}


def _check_account_status(value: str) -> str:
    normalized = (value or "").strip().lower()
    if normalized not in _ALLOWED_ACCOUNT_STATUSES:
        raise ValueError(f"status must be one of {sorted(_ALLOWED_ACCOUNT_STATUSES)}")
    return normalized


class UserPayload(BaseModel):
    phone: str
    name: str
    email: str | None = None
    # max_length bounds the scrypt input so an oversized payload cannot be used to
    # burn CPU on password hashing (same bound as auth.SignupPayload).
    password: str | None = Field(default=None, min_length=8, max_length=128)
    status: str = "active"
    is_loyalty: bool = Field(default=False, alias="isLoyalty")
    notes: str | None = None
    blocked_at: datetime | None = Field(default=None, alias="blockedAt")
    deleted_at: datetime | None = Field(default=None, alias="deletedAt")
    last_login_at: datetime | None = Field(default=None, alias="lastLoginAt")

    @field_validator("status")
    @classmethod
    def _validate_status(cls, v: str) -> str:
        return _check_account_status(v)


class AdminUserUpdatePayload(BaseModel):
    name: str | None = None
    is_loyalty: bool | None = Field(default=None, alias="isLoyalty")
    blocked: bool | None = None
    status: str | None = None

    @field_validator("status")
    @classmethod
    def _validate_status(cls, v: str | None) -> str | None:
        return None if v is None else _check_account_status(v)

    model_config = {"populate_by_name": True}


class AdminSetPasswordPayload(BaseModel):
    """Admin-initiated password set/reset for an app user.

    Bounds match every other password entry point (auth.SignupPayload,
    auth.ResetPasswordPayload): min 8 so it is consistent with what the app asks
    users for, max 128 so an oversized body cannot burn CPU inside hash_password.
    """

    password: str = Field(min_length=8, max_length=128)


class TravelerPayload(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    relation: str | None = None
    dob: str | None = None


class TravelerUpdatePayload(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    relation: str | None = None
    dob: str | None = None


def _serialize_traveler(row: AppUserTraveler) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "relation": row.relation,
        "dob": row.dob,
        "createdAt": row.created_at,
        "updatedAt": row.updated_at,
    }


def _ensure_admin_permission(row: AdminUser, flag: str) -> None:
    """SEC-3: mirror of admin.py's per-route permission gate — ``owner``/``super_admin``
    bypass the granular flags; every other admin must have the specific permission
    column (e.g. ``can_manage_users``) set, enforced server-side."""
    if (row.role or "").strip().lower() in {"super_admin", "owner"}:
        return
    if not getattr(row, flag, False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Admin permission '{flag}' is required.",
        )


def register_user_routes(app: FastAPI, get_db: Callable[..., Any]) -> None:
    def _require_permission(flag: str) -> Callable[..., AdminUser]:
        def _dep(
            claims: dict[str, Any] = Depends(get_token_claims),
            db: Session = Depends(get_db),
        ) -> AdminUser:
            row = require_active_subject(db, claims=claims, subject_type="admin")
            assert isinstance(row, AdminUser)
            _ensure_admin_permission(row, flag)
            return row

        return _dep

    def _require_active_actor(
        claims: dict[str, Any] = Depends(get_token_claims),
        db: Session = Depends(get_db),
    ) -> AdminUser | AppUser:
        row = require_active_subject(db, claims=claims)
        assert isinstance(row, (AdminUser, AppUser))
        return row

    def _require_user_actor(
        claims: dict[str, Any] = Depends(get_token_claims),
        db: Session = Depends(get_db),
    ) -> AppUser:
        row = require_active_subject(db, claims=claims, subject_type="user")
        assert isinstance(row, AppUser)
        return row

    @app.get("/api/v1/travelers/my")
    def list_my_travelers(
        db: Session = Depends(get_db),
        actor: AppUser = Depends(_require_user_actor),
    ) -> dict[str, Any]:
        rows = SupabaseStore(db).list_travelers(user_id=actor.id)
        return {"success": True, "data": {"travelers": [_serialize_traveler(r) for r in rows]}}

    @app.post("/api/v1/travelers/my")
    def create_my_traveler(
        payload: TravelerPayload,
        db: Session = Depends(get_db),
        actor: AppUser = Depends(_require_user_actor),
    ) -> dict[str, Any]:
        row = SupabaseStore(db).add_traveler(
            user_id=actor.id,
            name=payload.name,
            relation=payload.relation,
            dob=payload.dob,
        )
        return {"success": True, "data": {"traveler": _serialize_traveler(row)}}

    @app.patch("/api/v1/travelers/my/{traveler_id}")
    def update_my_traveler(
        traveler_id: int,
        payload: TravelerUpdatePayload,
        db: Session = Depends(get_db),
        actor: AppUser = Depends(_require_user_actor),
    ) -> dict[str, Any]:
        store = SupabaseStore(db)
        row = store.get_traveler(traveler_id=traveler_id, user_id=actor.id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Traveler not found")
        updated = store.update_traveler(row, name=payload.name, relation=payload.relation, dob=payload.dob)
        return {"success": True, "data": {"traveler": _serialize_traveler(updated)}}

    @app.delete("/api/v1/travelers/my/{traveler_id}")
    def delete_my_traveler(
        traveler_id: int,
        db: Session = Depends(get_db),
        actor: AppUser = Depends(_require_user_actor),
    ) -> dict[str, Any]:
        store = SupabaseStore(db)
        row = store.get_traveler(traveler_id=traveler_id, user_id=actor.id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Traveler not found")
        store.delete_traveler(row)
        return {"success": True, "data": {"deleted": True, "id": traveler_id}}

    def _soft_delete_user_row(user: AppUser) -> dict[str, Any]:
        if user.deleted_at is None or user.status != "deleted":
            user.status = "deleted"
            user.deleted_at = user.deleted_at or utcnow()
            user.updated_at = utcnow()
        return {
            "deleted": True,
            "id": user.id,
            "userId": user.id,
            "status": "deleted",
            "deletedAt": user.deleted_at,
        }

    @app.post("/api/v1/admin/users")
    def save_user(
        payload: UserPayload,
        db: Session = Depends(get_db),
        _: AdminUser = Depends(_require_permission("can_manage_users")),
    ) -> dict[str, Any]:
        # Audit #11: this /admin/-prefixed route is admin-only now. The old
        # non-admin self-profile branch (name/email/password, phone-ownership
        # checked) moved to PATCH /auth/me in auth.py, which owns all
        # self-service profile updates; self-delete is DELETE /auth/me.
        # Refuse a phone that already belongs to an admin_users row. The two tables
        # carry independent unique constraints, so a collision is possible — and it
        # makes password login ambiguous (auth._login_subject_with_password now has
        # to try both rows to work at all). Signup already refuses this; this is the
        # matching guard on the admin-created path.
        conflicting_admin = db.scalar(
            select(AdminUser).where(AdminUser.phone.in_(phone_lookup_candidates(payload.phone)))
        )
        if conflicting_admin is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This phone is already used by an admin account.",
            )
        data = payload.model_dump(by_alias=False)
        password = data.pop("password", None)
        if password is not None:
            data["password_hash"] = hash_password(password)
        user = SupabaseStore(db).ensure_user(**data)

        try:
            db.commit()
        except IntegrityError as exc:
            # M2: unique CI email index (migration 0035) — surface as a
            # conflict (matching update_auth_me in auth.py), not a 500.
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Email already in use",
            ) from exc
        db.refresh(user)
        return {"user": {"id": user.id, "phone": user.phone, "name": user.name, "status": user.status}}

    @app.get("/api/v1/admin/users")
    def list_users(
        db: Session = Depends(get_db),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        search: str | None = Query(default=None),
        include_deleted: bool = Query(default=False, alias="includeDeleted"),
        actor: AdminUser | AppUser = Depends(_require_active_actor),
    ) -> dict[str, Any]:
        if isinstance(actor, AdminUser):
            query = select(AppUser).order_by(AppUser.updated_at.desc(), AppUser.created_at.desc())
            if not include_deleted:
                query = query.where(AppUser.deleted_at.is_(None), AppUser.status != "deleted")
            normalized_search = str(search or "").strip()
            if normalized_search:
                compact = normalized_search.replace(" ", "").replace("-", "")
                phone_candidates = {compact}
                if compact and not compact.startswith("+"):
                    phone_candidates.add(f"+{compact}")
                phone_prefix_filters = [AppUser.phone.like(f"{candidate}%") for candidate in phone_candidates if candidate]
                query = query.where(
                    or_(
                        AppUser.name.ilike(f"%{normalized_search}%"),
                        *phone_prefix_filters,
                    )
                )
            rows_orm = db.scalars(
                query.offset(max(0, offset)).limit(max(1, min(limit, 500)))
            ).all()
            rows = []
            for user_row in rows_orm:
                row_dict = {
                    column.name: getattr(user_row, column.name)
                    for column in user_row.__table__.columns
                    if column.name != "password_hash"
                }
                # Derived boolean, never the hash itself. Without it a WhatsApp-only
                # signup is indistinguishable from an account that has a password,
                # so the admin UI could not label the action "Set" vs "Reset".
                row_dict["hasPassword"] = bool(user_row.password_hash)
                rows.append(row_dict)
        else:
            own_row = db.scalar(select(AppUser).where(AppUser.id == actor.id))
            filtered: list[dict[str, Any]] = []
            if own_row is not None:
                own_dict = {
                    column.name: getattr(own_row, column.name)
                    for column in own_row.__table__.columns
                    if column.name != "password_hash"
                }
                own_dict["hasPassword"] = bool(own_row.password_hash)
                filtered.append(own_dict)
            # BE-9: a non-admin only ever sees their own single row, so `offset`
            # would just drop it (and zero the count) for any offset >= 1. Ignore
            # offset in the self-scoped branch and always return the row.
            rows = filtered[: max(1, min(limit, 500))]
        normalized_rows = []
        for row in rows:
            user_id = row.get("id")
            status_value = str(row.get("status") or "active")
            blocked_at = row.get("blocked_at")
            is_blocked = status_value == "blocked" or blocked_at is not None
            normalized_rows.append(
                {
                    **row,
                    "userId": user_id,
                    "status": status_value,
                    "isBlocked": bool(is_blocked),
                    "isLoyalty": bool(row.get("is_loyalty", False)),
                    "updatedAt": row.get("updated_at"),
                    "appVersion": row.get("app_version"),
                    "appVersionUpdatedAt": row.get("app_version_updated_at"),
                }
            )
        return {"users": normalized_rows, "pagination": {"limit": limit, "offset": offset, "count": len(rows)}}

    @app.patch("/api/v1/admin/users/{user_id}")
    def admin_update_user(
        user_id: str,
        payload: AdminUserUpdatePayload,
        db: Session = Depends(get_db),
        _: AdminUser = Depends(_require_permission("can_manage_users")),
    ) -> dict[str, Any]:
        row = db.scalar(select(AppUser).where(AppUser.id == user_id))
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        if payload.name is not None and payload.name.strip():
            row.name = payload.name.strip()
        if payload.is_loyalty is not None:
            row.is_loyalty = bool(payload.is_loyalty)
        if payload.blocked is not None:
            if payload.blocked:
                row.blocked_at = row.blocked_at or utcnow()
                if row.status != "deleted":
                    row.status = "blocked"
            else:
                row.blocked_at = None
                if row.status == "blocked":
                    row.status = "active"
        if payload.status is not None and payload.status.strip():
            # Keep the timestamps in step with the status: sign-in and the push
            # audience read the timestamps, the admin list reads the status.
            row.status = payload.status.strip().lower()
            row.deleted_at = (row.deleted_at or utcnow()) if row.status == "deleted" else None
            row.blocked_at = (row.blocked_at or utcnow()) if row.status == "blocked" else None
        row.updated_at = utcnow()
        db.commit()
        db.refresh(row)
        return {
            "user": {
                "id": row.id,
                "userId": row.id,
                "name": row.name,
                "phone": row.phone,
                "email": row.email,
                "status": row.status,
                "isLoyalty": bool(row.is_loyalty),
                "isBlocked": row.status == "blocked" or row.blocked_at is not None,
            }
        }

    @app.post("/api/v1/admin/users/{user_id}/password")
    def admin_set_user_password(
        user_id: str,
        payload: AdminSetPasswordPayload,
        db: Session = Depends(get_db),
        actor: AdminUser = Depends(_require_permission("can_manage_users")),
    ) -> dict[str, Any]:
        """Set OR reset an app user's password.

        Works whether or not the user already had one: a WhatsApp/OTP-only signup
        has ``password_hash`` NULL, and assigning a hash is all that password login
        needs (auth._login_subject_with_password calls verify_password against this
        column and nothing else).

        This is a DEDICATED route rather than a field on PATCH /admin/users/{id}
        on purpose. The only pre-existing admin write that could set a password was
        POST /admin/users -> SupabaseStore.ensure_user, a full-row upsert that also
        resets email / is_loyalty / notes / blocked_at / deleted_at / last_login_at
        to their defaults — so using it to change a password quietly wiped
        unrelated account state.

        Bumping token_epoch evicts every device the user is currently signed in on,
        which is the point when you are resetting a password for someone who has
        lost control of their account. They sign in again with the new password.
        """
        # Per-ADMIN key, not per-IP: behind the load balancer every IP-scoped
        # bucket is shared by the whole company, so an IP limit here would let one
        # admin lock out the rest. Mirrors push_notification.py's send limiter.
        enforce_rate_limit(
            f"admin_pwd_set:admin:{actor.id}",
            max_events=20,
            window_seconds=3600,
            code="ADMIN_PASSWORD_SET_LIMIT",
        )
        row = db.scalar(select(AppUser).where(AppUser.id == user_id))
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        if row.deleted_at is not None or row.status == "deleted":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot set a password on a deleted account.",
            )
        # A BLOCKED user is deliberately allowed: blocking is reversible and
        # _is_row_active still refuses the login, so there is nothing to gain by
        # forcing the admin to unblock first.
        had_password = bool(row.password_hash)
        row.password_hash = hash_password(payload.password)
        row.token_epoch = int(row.token_epoch or 0) + 1
        row.updated_at = utcnow()
        db.commit()
        db.refresh(row)
        # Audit breadcrumb. There is no generic admin audit table in this schema
        # (esim_lifecycle_events is eSIM-scoped and every FK would be NULL), so a
        # structured log line is the trail. Never log the password or the hash.
        LOGGER.info(
            "admin.users.password_set actor=%s user=%s replaced_existing=%s",
            actor.id,
            row.id,
            had_password,
        )
        return {
            "user": {
                "id": row.id,
                "userId": row.id,
                "name": row.name,
                "phone": row.phone,
                "email": row.email,
                "status": row.status,
                "isLoyalty": bool(row.is_loyalty),
                "isBlocked": row.status == "blocked" or row.blocked_at is not None,
                "hasPassword": True,
            },
            "passwordSet": True,
            "replacedExisting": had_password,
        }

    @app.delete("/api/v1/admin/users/{user_id}")
    @app.delete("/admin/users/{user_id}")
    def delete_user_by_id(
        user_id: str,
        db: Session = Depends(get_db),
        _: AdminUser = Depends(_require_permission("can_manage_users")),
    ) -> dict[str, Any]:
        user_row = db.scalar(select(AppUser).where(AppUser.id == user_id))
        if user_row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        payload = _soft_delete_user_row(user_row)
        db.commit()
        return payload

    @app.delete("/api/v1/admin/users")
    @app.delete("/admin/users")
    def delete_user_by_lookup(
        user_id: str | None = Query(default=None, alias="userId"),
        phone: str | None = Query(default=None),
        db: Session = Depends(get_db),
        _: AdminUser = Depends(_require_permission("can_manage_users")),
    ) -> dict[str, Any]:
        user_row: AppUser | None = None
        if user_id:
            user_row = db.scalar(select(AppUser).where(AppUser.id == user_id))
        elif phone:
            user_row = db.scalar(select(AppUser).where(AppUser.phone.in_(phone_lookup_candidates(phone))))
        else:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Either userId or phone is required",
            )
        if user_row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        payload = _soft_delete_user_row(user_row)
        db.commit()
        return payload
