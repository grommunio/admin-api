# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2020 grommunio GmbH

import json

from sqlalchemy import Column, ForeignKey
from sqlalchemy.dialects.mysql import INTEGER, TEXT, VARCHAR
from sqlalchemy.orm import relationship

from tools.DataModel import DataModel, Id, Int, RefProp, Text

from . import DB


class AdminRoles(DataModel, DB.Base):
    __tablename__ = "admin_roles"

    ID = Column("id", INTEGER(10, unsigned=True), unique=True, primary_key=True)
    name = Column("name", VARCHAR(32), unique=True, nullable=False)
    description = Column("description", VARCHAR(256))

    permissions = relationship("AdminRolePermissionRelation", cascade="all, delete-orphan", single_parent=True)
    users = relationship("AdminUserRoleRelation", cascade="all, delete-orphan", back_populates="role")

    _dictmapping_ = ((Id(), Text("name", flags="patch")),
                     (Text("description", flags="patch"),),
                     (RefProp("permissions", flags="patch, managed", link="ID"),
                      RefProp("users", link="userID", flat="user", flags="patch")))


class AdminRolePermissionRelation(DataModel, DB.Base):
    __tablename__ = "admin_role_permission_relation"

    ID = Column("id", INTEGER(10, unsigned=True), primary_key=True)
    roleID = Column("role_id", INTEGER(10, unsigned=True), ForeignKey(AdminRoles.ID), nullable=False)
    permission = Column("permission", VARCHAR(64), nullable=False)
    _params = Column("parameters", TEXT)

    role = relationship(AdminRoles, back_populates="permissions")

    _dictmapping_ = ((Id(), Text("permission", flags="init"), {"attr": "params", "flags": "patch"}), (), (Int("roleID"),))

    @property
    def params(self):
        p = json.loads(self._params) if self._params is not None else None
        if p is not None and (type(p) == int or p == "*"):
            # Convert deprecated domainID entries to objects
            p = { "ID": p, "publicFolders": True }
        return p

    @params.setter
    def params(self, value):
        converted = { "ID": value } if type(value) == int or value == "*" else value
        self._params = json.dumps(converted, separators=(',', ':'))

    def __init__(self, props, role, *args, **kwargs):
        self.role = role
        self.fromdict(props, *args, **kwargs)

    def fromdict(self, patches, *args, **kwargs):
        if "permission" in patches:
            from tools.permissions import Permissions
            try:
                Permissions.create(patches["permission"], patches.get("params"))
            except KeyError as err:
                raise ValueError(*err.args)
        return DataModel.fromdict(self, patches, *args, **kwargs)


class AdminUserRoleRelation(DataModel, DB.Base):
    __tablename__ = "admin_user_role_relation"

    userID = Column("user_id", INTEGER(10, unsigned=True), ForeignKey("users.id", ondelete="cascade"), primary_key=True)
    roleID = Column("role_id", INTEGER(10, unsigned=True), ForeignKey(AdminRoles.ID), primary_key=True)

    user = relationship("Users", viewonly=True)
    role = relationship(AdminRoles, back_populates="users")

    _dictmapping_ = ((RefProp("user"),),
                     (RefProp("role"),))

    def __init__(self, userID, role, *args, **kwargs):
        self.userID = userID
        if isinstance(role, int):
            self.roleID = role
        else:
            self.role = role

from .users import Users
