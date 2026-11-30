# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 grommunio GmbH

"""Permission matrix tests, no database required.

Run from the source root: python3 -m unittest discover tests
"""

import os
import sys
import types
import unittest

from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.permissions import Permissions, SystemAdminPermission, SystemAdminROPermission, DomainAdminPermission, \
    DomainAdminROPermission, OrgAdminPermission, ResetPasswdPermission, DomainPurgePermission

ORG_DOMAINS = {1: (4, 5), 2: (6,)}


class _OrgID:
    def __eq__(self, orgID):
        return (orgID,)

    def in_(self, orgIDs):
        return tuple(orgIDs)


class _Query:
    def __init__(self, orgIDs=()):
        self.orgIDs = orgIDs

    def filter(self, orgIDs):
        return _Query(orgIDs)

    def with_entities(self, *args):
        return self

    def all(self):
        return [types.SimpleNamespace(ID=ID) for orgID in self.orgIDs for ID in ORG_DOMAINS.get(orgID, ())]


class _Domains:
    """Stand-in for orm.domains.Domains, as used by OrgAdminPermission."""
    ID = None
    orgID = _OrgID()
    query = _Query()


HOLDERS = {
    "SystemAdmin": SystemAdminPermission(),
    "SystemAdminRO": SystemAdminROPermission(),
    "DomainAdmin(5)": DomainAdminPermission({ "ID": 5, "publicFolders": False }),
    "DomainAdmin(*)": DomainAdminPermission({ "ID": "*", "publicFolders": False }),
    "DomainAdminRO(5)": DomainAdminROPermission({ "ID": 5, "publicFolders": False }),
    "OrgAdmin(1)": OrgAdminPermission(1),
    "OrgAdmin(*)": OrgAdminPermission("*"),
    "ResetPasswd": ResetPasswdPermission(),
    "DomainPurge": DomainPurgePermission(),
}


class PermissionMatrix(unittest.TestCase):
    def setUp(self):
        orm = types.ModuleType("orm")
        orm.domains = types.ModuleType("orm.domains")
        orm.domains.Domains = _Domains
        patcher = mock.patch.dict(sys.modules, {"orm": orm, "orm.domains": orm.domains})
        patcher.start()
        self.addCleanup(patcher.stop)

    def assertHolders(self, requested, expected):
        """Check that exactly the `expected` holders have the `requested` permission."""
        for name, permission in HOLDERS.items():
            with self.subTest(holder=name, requested=requested):
                self.assertEqual(requested in Permissions(permission), name in expected)

    def test_reset_passwd(self):
        self.assertHolders(ResetPasswdPermission(), {"SystemAdmin", "ResetPasswd"})

    def test_reset_passwd_combined(self):
        permissions = Permissions(DomainAdminPermission({ "ID": 5, "publicFolders": False }), OrgAdminPermission(1), DomainPurgePermission())
        self.assertNotIn(ResetPasswdPermission(), permissions)
        self.assertIn(ResetPasswdPermission(), Permissions(DomainAdminPermission({ "ID": 5, "publicFolders": False }), ResetPasswdPermission()))

    def test_reset_passwd_domains(self):
        def domains(*permissions):
            return Permissions(*permissions).resetPasswdDomains()

        for name in ("SystemAdmin", "ResetPasswd", "DomainAdmin(*)", "OrgAdmin(*)"):
            with self.subTest(holder=name):
                self.assertIsNone(domains(HOLDERS[name]))
                self.assertIsNone(domains(DomainAdminPermission({ "ID": 5, "publicFolders": False }), HOLDERS[name], OrgAdminPermission(1)))
        for name in ("SystemAdminRO", "DomainAdminRO(5)", "DomainPurge"):
            with self.subTest(holder=name):
                self.assertEqual(domains(HOLDERS[name]), set())
                self.assertEqual(domains(HOLDERS[name], DomainAdminPermission({ "ID": 7, "publicFolders": False })), {7})
        self.assertEqual(domains(), set())
        self.assertEqual(domains(DomainAdminPermission({ "ID": 5, "publicFolders": False })), {5})
        self.assertEqual(domains(DomainAdminPermission({ "ID": 5, "publicFolders": False }), DomainAdminPermission({ "ID": 7, "publicFolders": False })), {5, 7})
        self.assertEqual(domains(OrgAdminPermission(1)), {4, 5})
        self.assertEqual(domains(OrgAdminPermission(2)), {6})
        self.assertEqual(domains(OrgAdminPermission(3)), set())  # No domains
        self.assertEqual(domains(OrgAdminPermission(1), OrgAdminPermission(2), DomainAdminPermission({ "ID": 7, "publicFolders": False })), {4, 5, 6, 7})

    def test_any_domain_write(self):
        self.assertHolders(DomainAdminPermission({ "ID": "*", "publicFolders": False }),
                           {"SystemAdmin", "DomainAdmin(5)", "DomainAdmin(*)", "OrgAdmin(1)", "OrgAdmin(*)"})

    def test_domain_write(self):
        self.assertHolders(DomainAdminPermission({ "ID": 5, "publicFolders": False }),
                           {"SystemAdmin", "DomainAdmin(5)", "DomainAdmin(*)", "OrgAdmin(1)", "OrgAdmin(*)"})
        self.assertHolders(DomainAdminPermission({ "ID": 6, "publicFolders": False }), {"SystemAdmin", "DomainAdmin(*)", "OrgAdmin(*)"})

    def test_domain_read(self):
        self.assertHolders(DomainAdminROPermission({ "ID": 5, "publicFolders": False }), {"SystemAdmin", "SystemAdminRO", "DomainAdmin(5)", "DomainAdmin(*)",
                                                        "DomainAdminRO(5)", "OrgAdmin(1)", "OrgAdmin(*)"})
        self.assertHolders(DomainAdminROPermission({ "ID": 6, "publicFolders": False }), {"SystemAdmin", "SystemAdminRO", "DomainAdmin(*)", "OrgAdmin(*)"})

    def test_org_admin(self):
        self.assertHolders(OrgAdminPermission(1), {"SystemAdmin", "OrgAdmin(1)", "OrgAdmin(*)"})
        self.assertHolders(OrgAdminPermission(2), {"SystemAdmin", "OrgAdmin(*)"})

    def test_system_admin(self):
        self.assertHolders(SystemAdminPermission(), {"SystemAdmin"})

    def test_capabilities(self):
        self.assertEqual(DomainAdminPermission({ "ID": 5, "publicFolders": False }).capabilities(), {"DomainAdminRead", "DomainAdminWrite"})
        self.assertEqual(OrgAdminPermission(1).capabilities(), {"DomainAdminRead", "DomainAdminWrite", "OrgAdmin"})
        self.assertEqual(ResetPasswdPermission().capabilities(), {"ResetPasswd"})
        self.assertIn("ResetPasswd", SystemAdminPermission().capabilities())

    def test_from_db(self):
        roles = [types.SimpleNamespace(permission="DomainAdmin", params=5),
                 types.SimpleNamespace(permission="OrgAdmin", params=2)]
        permissions = Permissions.fromDB(roles)
        self.assertNotIn(ResetPasswdPermission(), permissions)
        self.assertIn(DomainAdminPermission({ "ID": 6, "publicFolders": False }), permissions)
        self.assertNotIn(DomainAdminPermission({ "ID": 4, "publicFolders": False }), permissions)
        self.assertNotIn("ResetPasswd", permissions.capabilities())
        roles.append(types.SimpleNamespace(permission="ResetPasswd", params=None))
        self.assertIn(ResetPasswdPermission(), Permissions.fromDB(roles))


if __name__ == "__main__":
    unittest.main()
