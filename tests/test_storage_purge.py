# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 grommunio GmbH

"""Tests for the removal of the stores of a domain, no database or exmdb required.

Run from the source root: python3 -m unittest discover tests
"""

import os
import sys
import unittest

from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import ExmdbError, Queries, Refused, StoreTest
from tools import storage

HOST = "mail.example.com"
DOMAIN = "/domain/example.com"
A, B, C = "/user/example.com/a", "/user/example.com/b", "/user/example.com/c"


class RemoveStores(StoreTest):
    def setUp(self):
        super().setUp()
        self.midbUnload = self.patch(mock.patch.object(storage, "midbUnload"))
        self.sleep = self.patch(mock.patch.object(storage.time, "sleep"))

    def remove(self, stores, *outcomes):
        Queries.outcomes[:] = outcomes
        self.removed = []
        return [path for path, reason in storage.removeStores(stores, self.removed.append)]

    def test_order(self):
        removed = []
        Queries.outcomes[:] = [Queries.EC_SUCCESS]*3
        self.assertEqual(storage.removeStores([(DOMAIN, None, False), (A, None, True), (B, HOST, True)],
                                              lambda path: removed.append((path, len(Queries.requests)))), [])
        self.assertEqual([request[1:5] for request in Queries.requests],
                         [("::1", "5000", A, True), (HOST, "5000", B, True), ("::1", "5000", DOMAIN, False)])
        self.assertEqual(removed, [(A, 1), (B, 2), (DOMAIN, 3)])
        self.assertEqual(self.midbUnload.call_count, 2)

    def test_public_store_kept(self):
        stores = [(A, HOST, True), (B, HOST, True), (DOMAIN, None, False)]
        with self.assertLogs("storage", "WARNING"):
            failed = self.remove(stores, Queries.EC_BUSY, Queries.EC_SUCCESS)
        self.assertEqual((failed, self.removed), ([A, DOMAIN], [B]))

    def test_incomplete(self):
        stores = [(A, None, True), (DOMAIN, None, False)]
        for outcome in (Queries.EC_WARN_WITH_ERRORS, ExmdbError("Connection closed unexpectedly")):
            with self.subTest(outcome=outcome), self.assertLogs("storage", "WARNING"):
                failed = self.remove(stores, outcome)
                self.assertEqual((failed, self.removed), ([A, DOMAIN], [A]))
        self.assertRaises(KeyboardInterrupt, self.remove, stores, KeyboardInterrupt())
        self.assertEqual(self.removed, [A])

    def test_unreachable(self):
        stores = [(A, HOST, True), (B, None, True), (C, HOST, True)]
        with self.assertLogs("storage", "WARNING"):
            failed = self.remove(stores, Refused("Connect failed: connection timeout"), Queries.EC_SUCCESS)
        self.assertEqual((failed, self.removed), ([A, C], [B]))
        self.assertEqual(self.midbUnload.call_count, 2)

    def test_lag(self):
        stores = [(A, None, True), (B, None, True), (C, None, True)]
        denied = Queries.EC_ACCESS_DENIED
        with self.assertLogs("storage", "WARNING"):
            failed = self.remove(stores, denied, Queries.EC_SUCCESS, *[denied]*6)
        self.assertEqual((failed, Queries.outcomes), ([B, C], []))
        self.assertEqual(self.sleep.call_count, 5)


if __name__ == "__main__":
    unittest.main()
