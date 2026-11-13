# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 grommunio GmbH

"""Tests for the creation of mailbox stores, no database or exmdb required.

Run from the source root: python3 -m unittest discover tests
"""

import os
import sys
import tempfile
import types
import unittest

from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import Exmdb, ExmdbError, Queries, Refused, Service, StoreTest, Unavailable
from tools import storage

HOST = "mail.example.com"
PATH = "/var/lib/gromox/user/example.com/user"
NOT_SERVED = Refused("exmdb call failed: Prefix not served", 4)


class Directories(unittest.TestCase):
    def test_candidates(self):
        candidates = storage.storeCandidates("/var/lib/gromox/user/", "user@example.com")
        self.assertEqual(candidates[:2], [PATH, PATH+"~1"])
        self.assertEqual(candidates[-1], PATH+"~20")
        self.assertEqual(storage.storeCandidates("/var/lib/gromox/domain", "example.com")[:2],
                         ["/var/lib/gromox/domain/example.com", "/var/lib/gromox/domain/example.com~1"])
        self.assertEqual(storage.storeCandidates("/data/"+HOST+"//", "user@example.com")[0], "/data/"+HOST+"/example.com/user")

    def test_dot_names(self):
        # These would name the directory of the domain and the one above it
        for name in (".", ".."):
            with self.subTest(name=name):
                self.assertEqual(storage.storeCandidates("/var/lib/gromox/user/", name+"@example.com")[0],
                                 "/var/lib/gromox/user/example.com/"+name+"~1")

    def test_nested(self):
        for first, second, nested in (("/data/user/", "/data/user", True), ("/data", "/data/domain/", True),
                                      ("/data/user", "/data/users", False), ("/data/user", "/data/domain", False)):
            with self.subTest(first=first, second=second):
                self.assertIs(storage.nestedDirs(first, second), nested)
                self.assertIs(storage.nestedDirs(second, first), nested)


class RepairPermissions(StoreTest):
    def setUp(self):
        super().setUp()
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.prefix = os.path.join(tempdir.name, "user")
        self.domain = os.path.join(self.prefix, "example.com")
        self.other = os.path.join(tempdir.name, "other")
        for directory in (self.prefix, self.domain, self.other):
            os.mkdir(directory)
            os.chmod(directory, 0o755)
        self.patch(mock.patch.dict(storage.Config["options"], {"userPrefix": self.prefix+"/",
                                                              "domainPrefix": os.path.join(tempdir.name, "domain"),
                                                              "fileGid": os.getegid()}))

    @staticmethod
    def mode(path):
        return os.stat(path).st_mode & 0o7777

    def test_parents(self):
        os.mkdir(os.path.join(self.domain, "sub"), 0o700)
        maildir = os.path.join(self.domain, "sub", "user")
        with self.assertLogs("storage", "WARNING"):
            self.assertTrue(storage.repairPermissions(maildir))
        self.assertEqual([self.mode(path) for path in (self.prefix, self.domain, os.path.dirname(maildir))],
                         [0o755, 0o775, 0o720])
        self.assertFalse(storage.repairPermissions(maildir))

    def test_owner(self):
        maildir = os.path.join(self.domain, "user")
        with mock.patch.object(storage.os, "geteuid", return_value=os.stat(self.domain).st_uid+1):
            self.assertFalse(storage.repairPermissions(maildir))
        self.assertEqual(self.mode(self.domain), 0o755)
        with mock.patch.object(storage.os, "geteuid", return_value=0), self.assertLogs("storage", "WARNING"):
            self.assertTrue(storage.repairPermissions(maildir))
        self.assertEqual(self.mode(self.domain), 0o775)

    def test_group(self):
        host = os.path.join(self.prefix, "mail.example.com")
        os.mkdir(host)
        os.chmod(host, 0o755)
        maildir = os.path.join(host, "example.com", "user")
        with mock.patch.object(storage.shutil, "chown", side_effect=PermissionError(1, "Operation not permitted")):
            self.assertFalse(storage.repairPermissions(maildir))
        with mock.patch.dict(storage.Config["options"], {"fileGid": None}):
            self.assertFalse(storage.repairPermissions(maildir))
        self.assertEqual(self.mode(host), 0o755)
        with mock.patch.object(storage.shutil, "chown") as chown, self.assertLogs("storage", "WARNING"):
            self.assertTrue(storage.repairPermissions(maildir))
        chown.assert_called_once_with(mock.ANY, group=os.getegid())
        self.assertEqual(self.mode(host), 0o775)

    def test_outside_prefix(self):
        os.symlink(self.other, os.path.join(self.prefix, "example.org"))
        for path in (os.path.join(self.other, "user"), os.path.join(self.prefix, "..", "other", "user"),
                     self.prefix+"2/example.com/user", os.path.join(self.prefix, "example.org", "user")):
            with self.subTest(path=path):
                self.assertFalse(storage.repairPermissions(path))
        self.assertEqual(self.mode(self.other), 0o755)


class CreateStore(StoreTest):
    def setUp(self):
        super().setUp()
        self.sleep = self.patch(mock.patch.object(storage.time, "sleep"))
        self.repair = self.patch(mock.patch.object(storage, "repairPermissions", return_value=False))

    def create(self, *outcomes):
        Queries.outcomes[:] = outcomes
        return storage._createStore(Exmdb, HOST, PATH, True)

    def assertFails(self, code, text, *outcomes):
        with self.assertRaises(storage.StoreError) as raised:
            self.create(*outcomes)
        self.assertEqual(raised.exception.code, code)
        self.assertIn(text, str(raised.exception))

    def test_results(self):
        self.assertTrue(self.create(Queries.EC_SUCCESS))
        self.assertFalse(self.create(Queries.EC_DUPLICATE_NAME))
        for result, code, text in ((Queries.EC_NOT_SUPPORTED, 503, "gromox on "+HOST),
                                   (Queries.EC_BUSY, 503, "is busy"),
                                   (Queries.EC_STORAGE_ACCESS_DENIED, 500, "cannot write"),
                                   (Queries.EC_ACCESS_DENIED, 500, "refused to create"),
                                   (Queries.EC_INVALID_PARAM, 500, "ecInvalidParam")):
            with self.subTest(result=hex(result)):
                self.assertFails(code, text, result)
        self.sleep.assert_not_called()

    def test_lag(self):
        self.assertTrue(self.create(NOT_SERVED, Queries.EC_NOT_FOUND, Queries.EC_SUCCESS))
        self.assertEqual(self.sleep.call_args_list, [mock.call(0.2), mock.call(0.4)])
        self.assertFails(500, "ecNotFound", *[Queries.EC_NOT_FOUND]*6)
        self.assertFails(500, "does not serve", *[NOT_SERVED]*6)

    def test_no_answer(self):
        for outcome, text in ((Refused("Connect failed: connection timeout"), "is not available"),
                              (Refused("exmdb call failed: Access denied", 1), "exmdb_hosts_allow"),
                              (ExmdbError("exmdb call failed: Dispatch error", 8), "did not answer")):
            with self.subTest(outcome=outcome):
                self.assertFails(503, text, outcome)

    def test_repair(self):
        denied = Queries.EC_STORAGE_ACCESS_DENIED
        self.repair.return_value = True
        self.assertTrue(self.create(denied, Queries.EC_SUCCESS))
        self.repair.assert_called_once_with(PATH)
        self.assertFails(500, "cannot write", denied, denied)


class Setup(StoreTest):
    def setUp(self):
        super().setUp()
        self.commits = []
        self.session = types.SimpleNamespace(commit=self.commit)
        self.user = types.SimpleNamespace(username="user@example.com", maildir="", homeserver=None)
        self.taken = self.patch(mock.patch.object(storage.StoreSetup, "taken", return_value=False))
        self.portrait = self.patch(mock.patch.object(storage, "setDefaultPortrait"))
        self.patch(mock.patch.dict(storage.Config["options"], {"userPrefix": "/var/lib/gromox/user/",
                                                              "domainPrefix": "/var/lib/gromox/domain/"}))

    def commit(self):
        self.commits.append((self.user.maildir, len(Queries.requests)))

    def setup(self, *outcomes):
        Queries.outcomes[:] = outcomes
        setup = storage.UserSetup(self.user, self.session, "/var/lib/gromox/user/")
        setup.run()
        return setup

    def assertFails(self, code, text, *outcomes):
        with self.assertLogs("storage", "ERROR"):
            setup = self.setup(*outcomes)
        self.assertFalse(setup.success)
        self.assertEqual(setup.errorCode, code)
        self.assertIn(text, setup.error)
        self.portrait.assert_not_called()

    def test_user(self):
        self.assertTrue(self.setup(Queries.EC_SUCCESS).success)
        self.assertEqual(self.commits, [(PATH, 0)])
        self.assertEqual(Queries.requests, [("createStore", "::1", "5000", PATH, True, PATH)])
        self.portrait.assert_called_once_with(self.user)

    def test_domain(self):
        domain = types.SimpleNamespace(domainname="example.com", homedir="", homeserver=types.SimpleNamespace(hostname=HOST))
        Queries.outcomes.append(Queries.EC_SUCCESS)
        setup = storage.DomainSetup(domain, self.session, "/var/lib/gromox/domain/"+HOST)
        setup.run()
        path = "/var/lib/gromox/domain/"+HOST+"/example.com"
        self.assertTrue(setup.success)
        self.assertEqual(domain.homedir, path)
        self.assertEqual(Queries.requests, [("createStore", HOST, "5000", path, False, path)])
        self.portrait.assert_not_called()

    def test_taken(self):
        self.taken.side_effect = (True, False, True, False)
        self.assertTrue(self.setup(Queries.EC_DUPLICATE_NAME, Queries.EC_SUCCESS).success)
        self.assertEqual(self.commits, [(PATH+"~1", 0), (PATH+"~3", 1)])

    def test_refused(self):
        with mock.patch.object(Exmdb, "storeRpc", False):
            self.assertFails(503, "python3-pyexmdb >= 1.12")
        with mock.patch.object(Service, "exmdb", Unavailable()):
            self.assertFails(503, "not available")
        with mock.patch.dict(storage.Config["options"], {"domainPrefix": "/var/lib/gromox/user/domain"}):
            self.assertFails(500, "userPrefix and domainPrefix")
        with mock.patch.object(self.user, "username", "u"*96+"@example.com"):
            self.assertFails(400, "longer than 128 characters")
        self.taken.return_value = True
        self.assertFails(500, "unused directory")
        self.assertEqual(self.commits, [])

    def test_busy(self):
        # Not a reason to try the next directory
        self.assertFails(503, "is busy", Queries.EC_BUSY)
        self.assertEqual(len(self.commits), 1)


if __name__ == "__main__":
    unittest.main()
