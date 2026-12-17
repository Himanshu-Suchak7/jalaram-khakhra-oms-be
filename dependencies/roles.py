from fastapi import Depends, HTTPException, status

from dependencies.auth import AuthenticatedUser, TenantContext, get_current_user, get_tenant_context


def admin_required(ctx: TenantContext = Depends(get_tenant_context)) -> TenantContext:
    if ctx.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    return ctx


def super_admin_required(auth_user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    if not auth_user.is_super_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Platform super-admin access required",
        )
    return auth_user
