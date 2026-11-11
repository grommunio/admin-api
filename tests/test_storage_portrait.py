# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 grommunio GmbH

"""Tests for the default portrait of new users, no database or exmdb required.

Run from the source root: python3 -m unittest discover tests
"""

import os
import sys
import tempfile
import types
import unittest

from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools import storage

PORTRAIT = b"\xff\xd8\xff\xe0portrait"


class DefaultPortrait(unittest.TestCase):
    def setUp(self):
        self.client = mock.Mock(**{"resolveNamedProperties.return_value": [0x8123], "setStoreProperties.return_value": []})
        self.exmdb = mock.Mock(TaggedPropval=lambda tag, value: (tag, value), **{"user.return_value": self.client})
        self.user = types.SimpleNamespace(username="user@example.com")
        services = types.ModuleType("services")
        services.Service = mock.MagicMock()
        services.Service.return_value.__enter__.return_value = self.exmdb
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        with open(os.path.join(tempdir.name, "portrait.jpg"), "wb") as file:
            file.write(PORTRAIT)
        patcher = mock.patch.dict(sys.modules, {"services": services})
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(storage.Config["options"], {"dataPath": tempdir.name, "portrait": "portrait.jpg"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_photo(self):
        storage.setDefaultPortrait(self.user)
        self.exmdb.user.assert_called_once_with(self.user)
        self.client.setStoreProperties.assert_called_once_with(0, [(0x81230102, PORTRAIT)])

    def test_failures(self):
        for request, failure in (("resolveNamedProperties", {"return_value": [0]}),
                                 ("setStoreProperties", {"return_value": [object()]}),
                                 ("setStoreProperties", {"side_effect": RuntimeError("exmdb call failed: Dispatch error")})):
            with self.subTest(request=request, failure=failure), mock.patch.object(self.client, request, **failure), \
                 self.assertLogs("storage", "WARNING"):
                storage.setDefaultPortrait(self.user)

    def test_no_portrait(self):
        with mock.patch.dict(storage.Config["options"], {"portrait": "missing.jpg"}):
            storage.setDefaultPortrait(self.user)
        self.exmdb.user.assert_not_called()


if __name__ == "__main__":
    unittest.main()
