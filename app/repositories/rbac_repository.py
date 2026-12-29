from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.user import User


class RBACRepository:

    # =========================
    # User
    # =========================

    @staticmethod
    def get_user(db: Session, user_id: str):
        return db.query(User).filter(User.id == user_id).first()

    @staticmethod
    def permission_names_for_user(db: Session, user_id) -> set[str]:
        """Every permission this person's roles grant today - one query.

        Read from the database each time it is asked, never from a login
        token: a permission taken off a role has to stop working at once, not
        when the token the person signed in with runs out.
        """

        from app.models.user_role import UserRole

        rows = (
            db.query(Permission.permission_name)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .join(UserRole, UserRole.role_id == RolePermission.role_id)
            .filter(UserRole.user_id == user_id)
            .all()
        )

        return {row[0] for row in rows}

    # =========================
    # Permission CRUD
    # =========================

    @staticmethod
    def create_permission(
        db: Session,
        permission: Permission,
    ):
        existing = (
            db.query(Permission)
            .filter(Permission.permission_name == permission.permission_name)
            .first()
        )

        if existing:
            raise HTTPException(
                status_code=409,
                detail=f"Permission '{permission.permission_name}' already exists.",
            )

        try:
            db.add(permission)
            db.commit()
            db.refresh(permission)
            return permission

        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=409, detail="Permission already exists.")

        except SQLAlchemyError:
            db.rollback()
            raise HTTPException(status_code=500, detail="Failed to create permission.")

    @staticmethod
    def get_permissions(db: Session):
        return db.query(Permission).order_by(Permission.permission_name).all()

    @staticmethod
    def get_permission_by_id(
        db: Session,
        permission_id: str,
    ):
        return db.query(Permission).filter(Permission.id == permission_id).first()

    @staticmethod
    def get_permission_by_name(
        db: Session,
        permission_name: str,
    ):
        return (
            db.query(Permission)
            .filter(Permission.permission_name == permission_name)
            .first()
        )

    @staticmethod
    def delete_permission(
        db: Session,
        permission: Permission,
    ):
        try:
            db.query(RolePermission).filter(RolePermission.permission_id == permission.id).delete(synchronize_session=False)
            db.delete(permission)
            db.commit()

        except SQLAlchemyError as e:
            db.rollback()
            raise HTTPException(status_code=500, detail=f"Failed to delete permission: {str(e)}")

    # =========================
    # Role CRUD
    # =========================

    @staticmethod
    def create_role(
        db: Session,
        role: Role,
    ):
        existing = db.query(Role).filter(Role.role_name == role.role_name).first()

        if existing:
            raise HTTPException(
                status_code=409, detail=f"Role '{role.role_name}' already exists."
            )

        try:
            db.add(role)
            db.commit()
            db.refresh(role)
            return role

        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=409, detail="Role already exists.")

        except SQLAlchemyError:
            db.rollback()
            raise HTTPException(status_code=500, detail="Failed to create role.")

    @staticmethod
    def get_roles(db: Session):
        return db.query(Role).order_by(Role.role_name).all()

    @staticmethod
    def get_role_by_id(
        db: Session,
        role_id: str,
    ):
        return db.query(Role).filter(Role.id == role_id).first()

    @staticmethod
    def get_role_by_name(
        db: Session,
        role_name: str,
    ):
        return db.query(Role).filter(Role.role_name == role_name).first()

    @staticmethod
    def delete_role(
        db: Session,
        role: Role,
    ):
        if role.role_name == "Super Admin":
            raise HTTPException(
                status_code=400,
                detail="The system 'Super Admin' role cannot be deleted."
            )

        from app.models.user_role import UserRole
        try:
            # Delete associated role permissions and user roles first to prevent foreign key violations
            db.query(RolePermission).filter(RolePermission.role_id == role.id).delete(synchronize_session=False)
            db.query(UserRole).filter(UserRole.role_id == role.id).delete(synchronize_session=False)
            
            db.delete(role)
            db.commit()

        except SQLAlchemyError as e:
            db.rollback()
            raise HTTPException(status_code=500, detail=f"Failed to delete role: {str(e)}")

    # =========================
    # Role Permissions
    # =========================

    @staticmethod
    def add_permission_to_role(
        db: Session,
        role_permission: RolePermission,
    ):
        existing = (
            db.query(RolePermission)
            .filter(
                RolePermission.role_id == role_permission.role_id,
                RolePermission.permission_id == role_permission.permission_id,
            )
            .first()
        )

        if existing:
            raise HTTPException(
                status_code=409, detail="Permission is already assigned to this role."
            )

        try:
            db.add(role_permission)
            db.commit()
            db.refresh(role_permission)
            return role_permission

        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=409, detail="Permission is already assigned to this role."
            )

        except SQLAlchemyError:
            db.rollback()
            raise HTTPException(
                status_code=500, detail="Failed to assign permission to role."
            )

    @staticmethod
    def get_role_permissions(
        db: Session,
        role_id: str,
    ):
        permissions = (
            db.query(Permission)
            .join(
                RolePermission,
                Permission.id == RolePermission.permission_id,
            )
            .filter(RolePermission.role_id == role_id)
            .order_by(Permission.permission_name)
            .all()
        )

        return permissions

    @staticmethod
    def get_role_permission(
        db: Session,
        role_id: str,
        permission_id: str,
    ):
        return (
            db.query(RolePermission)
            .filter(
                RolePermission.role_id == role_id,
                RolePermission.permission_id == permission_id,
            )
            .first()
        )

    @staticmethod
    def assign_permission_to_role(
        db: Session,
        role_permission: RolePermission,
    ):
        db.add(role_permission)
        db.commit()
        db.refresh(role_permission)
        return role_permission

    @staticmethod
    def get_permissions_by_role(
        db: Session,
        role_id: str,
    ):
        return (
            db.query(Permission)
            .join(
                RolePermission,
                Permission.id == RolePermission.permission_id,
            )
            .filter(RolePermission.role_id == role_id)
            .all()
        )

    @staticmethod
    def remove_permission_from_role(
        db: Session,
        role_permission: RolePermission,
    ):
        db.delete(role_permission)
        db.commit()
