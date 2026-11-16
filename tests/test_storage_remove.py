# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 grommunio GmbH

"""Tests for the removal of mailbox stores, no database or exmdb required.

Run from the source root: python3 -m unittest discover tests
"""

import os
import sys
import types
import unittest

from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import ExmdbError, Queries, Refused, ServiceUnavailableError, StoreTest
from tools import storage
from tools.tasq import TasQServer, Task, Worker

HOST = "mail.example.com"
PATH = "/var/lib/gromox/user/example.com/user"
NOT_SERVED = Refused("exmdb call failed: Prefix not served", 4)


class _Query:
    user = None

    def filter(self, *args):
        return self

    with_for_update = populate_existing = filter

    def first(self):
        return None if self.user.deleted else self.user


class _User:
    """Stand-in for orm.users.Users, as used by the deletion."""
    NORMAL = 0
    SUSPENDED = 1
    DELETED = 3
    CONTACT = 5
    USER_MASK = 0x07

    ID = 5
    username = "user@example.com"
    maildir = PATH
    homeserver = None
    chatID = None
    chat = False
    addressStatus = 0x10
    deleted = False
    query = _Query()

    @property
    def status(self):
        return self.addressStatus & self.USER_MASK

    @status.setter
    def status(self, value):
        self.addressStatus = self.addressStatus & ~self.USER_MASK | value

    def delete(self, deleteChatUser=True):
        if self.ID == 0:
            raise ValueError("Cannot delete superuser")
        self.deleted = True


class RemoveStore(StoreTest):
    def setUp(self):
        super().setUp()
        self.midbUnload = self.patch(mock.patch.object(storage, "midbUnload"))
        self.sleep = self.patch(mock.patch.object(storage.time, "sleep"))
        self.repair = self.patch(mock.patch.object(storage, "repairPermissions", return_value=False))

    def remove(self, *outcomes, **kwargs):
        Queries.outcomes[:] = outcomes
        return storage.removeStore(PATH, HOST, **kwargs)

    def assertFails(self, code, text, *outcomes):
        with self.assertRaises(storage.StoreError) as raised:
            self.remove(*outcomes)
        self.assertEqual(raised.exception.code, code)
        self.assertIn(text, str(raised.exception))

    def assertInUse(self, touched, *outcomes, **kwargs):
        with self.assertRaises(storage.StoreInUseError) as raised:
            self.remove(*outcomes, **kwargs)
        self.assertIs(raised.exception.touched, touched)

    def test_results(self):
        self.remove(Queries.EC_SUCCESS)
        self.assertEqual(Queries.requests, [("deleteStore", HOST, "5000", PATH, True, PATH)])
        self.assertEqual(self.midbUnload.call_args[0][:2], (PATH, HOST))
        self.assertInUse(False, Queries.EC_BUSY)
        self.assertInUse(True, Queries.EC_WARN_WITH_ERRORS)
        for result, code, text in ((Queries.EC_NOT_SUPPORTED, 503, "gromox on "+HOST),
                                   (Queries.EC_STORAGE_ACCESS_DENIED, 500, "cannot write"),
                                   (Queries.EC_INVALID_PARAM, 500, "refused to remove"),
                                   (Queries.EC_ERROR, 500, "ecError")):
            with self.subTest(result=hex(result)):
                self.assertFails(code, text, result)
        self.sleep.assert_not_called()

    def test_no_answer(self):
        self.assertInUse(False, Refused("Connect failed: connection timeout"))
        self.assertInUse(False, Refused("exmdb call failed: Access denied", 1))
        self.assertInUse(True, ExmdbError("Connection closed unexpectedly"))

    def test_lag(self):
        self.remove(Queries.EC_ACCESS_DENIED, NOT_SERVED, Queries.EC_NOT_FOUND, Queries.EC_SUCCESS)
        self.assertEqual(self.sleep.call_count, 3)
        self.assertFails(500, "refused to remove", *[Queries.EC_ACCESS_DENIED]*6)

    def test_in_use(self):
        busy = Queries.EC_BUSY
        self.remove(busy, busy, Queries.EC_SUCCESS, attempts=3)
        self.assertEqual(self.midbUnload.call_count, 3)
        self.assertInUse(False, busy, busy, busy, attempts=3)

    def test_repair(self):
        denied = Queries.EC_STORAGE_ACCESS_DENIED
        self.repair.return_value = True
        self.remove(denied, Queries.EC_SUCCESS)
        self.repair.assert_called_once_with(PATH)
        self.assertFails(500, "cannot write", denied, denied)


class RemoveUser(StoreTest):
    def setUp(self):
        super().setUp()
        self.user = _Query.user = _User()
        self.commits = []
        orm = types.ModuleType("orm")
        orm.DB = types.SimpleNamespace(session=mock.Mock(**{"commit.side_effect": self.commit}))
        orm.users = types.ModuleType("orm.users")
        orm.users.Users = _User
        orm.misc = types.ModuleType("orm.misc")
        orm.misc.TasQ = None
        self.patch(mock.patch.dict(sys.modules, {"orm": orm, "orm.users": orm.users, "orm.misc": orm.misc}))
        self.patch(mock.patch.object(storage, "midbUnload"))
        self.patch(mock.patch.object(storage.time, "sleep"))
        self.patch(mock.patch.dict(storage.Config["tasq"], {"disabled": False}))
        self.online = self.patch(mock.patch.object(TasQServer, "online", return_value=False))
        self.patch(mock.patch.object(TasQServer, "cancelUserDeletion", return_value=[]))
        self.task = types.SimpleNamespace(ID=7, message="")
        self.create = self.patch(mock.patch.object(TasQServer, "create", return_value=self.task))

    def commit(self):
        self.commits.append((self.user.status, len(Queries.requests)))

    def remove(self, *outcomes, deleteFiles=True, **kwargs):
        Queries.outcomes[:] = outcomes
        return storage.removeUser(self.user.ID, deleteFiles, **kwargs)

    def dispatch(self, error, attempt=0):
        self.user.status = _User.DELETED
        with mock.patch.object(storage, "tryRemoveUser", side_effect=error):
            return Worker().dispatch(Task(1, "delUser", {"userID": 5, "deleteFiles": True, "attempt": attempt}))

    def test_deleted(self):
        self.assertIsNone(self.remove(Queries.EC_SUCCESS))
        self.assertEqual(self.commits[0], (_User.DELETED, 0))
        self.assertEqual(Queries.requests, [("deleteStore", "::1", "5000", PATH, True, PATH)])
        self.assertTrue(self.user.deleted)

    def test_keep_files(self):
        self.assertIsNone(self.remove(None, deleteFiles=False))
        self.assertEqual([request[0] for request in Queries.requests], ["unloadStore"])
        self.assertEqual(self.commits, [(_User.NORMAL, 1)])
        self.assertTrue(self.user.deleted)

    def test_superuser(self):
        self.user.ID = 0
        self.assertRaises(ValueError, self.remove)
        self.assertEqual(self.user.status, _User.NORMAL)
        self.assertEqual(Queries.requests, [])

    def test_refused(self):
        self.user.status = _User.SUSPENDED
        self.assertRaises(storage.StoreError, self.remove, Queries.EC_NOT_SUPPORTED)
        self.assertEqual(self.commits, [(_User.DELETED, 0), (_User.SUSPENDED, 1)])
        self.assertEqual(self.user.addressStatus, 0x11)
        self.user.status = _User.DELETED
        self.assertRaises(storage.StoreError, self.remove, Queries.EC_NOT_SUPPORTED)
        self.assertEqual(self.user.status, _User.DELETED)

    def test_unexpected(self):
        self.user.status = _User.SUSPENDED
        with mock.patch.object(storage, "tryRemoveUser", side_effect=RuntimeError("Lock wait timeout exceeded")):
            self.assertRaises(RuntimeError, self.remove)
        self.assertEqual(self.user.status, _User.SUSPENDED)

    def test_in_use(self):
        busy = Queries.EC_BUSY
        with self.assertRaises(storage.StoreInUseError) as raised:
            self.remove(busy, busy, busy)
        self.assertFalse(raised.exception.touched)
        self.assertEqual(self.user.status, _User.NORMAL)
        self.create.assert_not_called()

    def test_incomplete(self):
        for outcome in (Queries.EC_WARN_WITH_ERRORS, ExmdbError("Connection closed unexpectedly")):
            with self.subTest(outcome=outcome):
                self.user.status = _User.NORMAL
                self.assertRaises(storage.StoreInUseError, self.remove, outcome)
                self.assertEqual(self.user.status, _User.DELETED)
        self.user.status = _User.NORMAL
        with mock.patch.object(_User, "delete", side_effect=RuntimeError("Deadlock found")):
            self.assertRaises(storage.StoreInUseError, self.remove, Queries.EC_SUCCESS)
        self.assertEqual(self.user.status, _User.DELETED)

    def test_deferred(self):
        self.online.return_value = True
        for outcome, text in ((Queries.EC_BUSY, "in use"), (Refused("Connect failed: connection timeout"), "not available"),
                              (Queries.EC_WARN_WITH_ERRORS, "could not remove all files")):
            with self.subTest(outcome=outcome):
                self.user.status = _User.NORMAL
                self.assertIs(self.remove(outcome, attempts=1, permission="permission"), self.task)
                self.assertIn(text, self.task.message)
                self.assertEqual(self.user.status, _User.DELETED)
        self.create.assert_called_with("delUser", mock.ANY, permission="permission", inline=False)
        self.assertTrue(self.create.call_args[0][1]["deleteFiles"])

    def test_deferral_fails(self):
        self.online.return_value = True
        for error in (RuntimeError("Lock wait timeout exceeded"), KeyboardInterrupt()):
            for outcome, status in ((Queries.EC_BUSY, _User.SUSPENDED), (Queries.EC_WARN_WITH_ERRORS, _User.DELETED)):
                with self.subTest(error=error, outcome=outcome):
                    self.create.side_effect = error
                    self.user.status = _User.SUSPENDED
                    self.assertRaises(type(error), self.remove, outcome, attempts=1)
                    self.assertEqual(self.user.status, status)

    def test_changed(self):
        with mock.patch.object(storage, "_markDeleted", return_value=None), self.assertRaises(storage.StoreError) as raised:
            self.remove()
        self.assertEqual(raised.exception.code, 409)
        self.assertEqual(Queries.requests, [])

    def test_task_retry(self):
        task = self.dispatch(storage.StoreInUseError("Mailbox store is in use"))
        self.assertEqual((task.state, task.params["attempt"]), (Task.QUEUED, 1))
        self.assertIn("Mailbox store is in use", task.message)
        with self.assertLogs("tasq", "WARNING"):
            task = self.dispatch(storage.StoreError("refused"), 3)
        self.assertEqual((task.state, task.params["attempt"]), (Task.QUEUED, 4))

    def test_task_fails(self):
        for error, attempt in ((storage.StoreError("not offered", 503), 0),
                               (storage.StoreInUseError("Mailbox store is in use"), len(Worker._deleteUserRetryDelays))):
            with self.subTest(error=error), self.assertLogs("tasq", "WARNING"):
                task = self.dispatch(error, attempt)
                self.assertEqual(task.state, Task.ERROR)
                self.assertIn(str(error), task.message)


class RequireStore(StoreTest):
    def require(self, *outcomes):
        Queries.outcomes[:] = outcomes
        storage.requireStore(_User())

    def test_exists(self):
        self.require([])
        self.assertEqual(Queries.requests, [("getAllStoreProperties", "::1", "5000", PATH, True, PATH)])

    def test_missing(self):
        self.assertRaises(ValueError, self.require, ExmdbError("exmdb call failed: Dispatch error", 8))
        for outcome in (Refused("Connect failed: connection timeout"), NOT_SERVED,
                        ExmdbError("exmdb call failed: Dispatch error")):  # pyexmdb < 1.12 does not tell the code
            with self.subTest(outcome=outcome):
                self.assertRaises(ServiceUnavailableError, self.require, outcome)


if __name__ == "__main__":
    unittest.main()
