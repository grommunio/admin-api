# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 grommunio GmbH

"""Stand-ins for the exmdb service, shared by the store management tests."""

import sys
import types
import unittest

from unittest import mock


class ServiceUnavailableError(Exception):
    pass


class ExmdbError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class Refused(ExmdbError):
    """Raised when the connection is made, any other error is raised by the request."""


class Queries:
    """Stand-in for pyexmdb.ExmdbQueries, each connection takes the next of `outcomes` as answer to its request."""
    EC_SUCCESS = 0x00000000
    EC_WARN_WITH_ERRORS = 0x00040380
    EC_ERROR = 0x80004005
    EC_STORAGE_ACCESS_DENIED = 0x80030005
    EC_NOT_SUPPORTED = 0x80040102
    EC_BUSY = 0x8004010B
    EC_NOT_FOUND = 0x8004010F
    EC_DUPLICATE_NAME = 0x80040604
    EC_ACCESS_DENIED = 0x80070005
    EC_INVALID_PARAM = 0x80070057

    outcomes = []
    requests = []

    def __init__(self, host, port, homedir, isPrivate):
        self.connection = (host, port, homedir, isPrivate)
        self.outcome = self.outcomes.pop(0)
        if isinstance(self.outcome, Refused):
            raise self.outcome

    def __getattr__(self, name):
        def request(*args):
            self.requests.append((name,)+self.connection+args)
            if isinstance(self.outcome, BaseException):
                raise self.outcome
            return self.outcome
        return request


class Exmdb:
    ExmdbError = ExmdbError
    ExmdbQueries = Queries
    host = "::1"
    port = "5000"
    storeRpc = True


class Unavailable:
    def __getattr__(self, name):
        raise ServiceUnavailableError("Service 'exmdb@default' is currently not available")


class Service:
    """Stand-in for services.Service, handing out `exmdb`."""
    SUPPRESS_NONE, SUPPRESS_INOP, SUPPRESS_ALL = range(3)
    exmdb = Exmdb

    def __init__(self, name, errors=SUPPRESS_NONE):
        pass

    def __enter__(self):
        return self.exmdb

    def __exit__(self, *args):
        pass

    def service(self):
        return self.exmdb


class StoreTest(unittest.TestCase):
    def setUp(self):
        Queries.outcomes, Queries.requests = [], []
        services = types.ModuleType("services")
        services.Service = Service
        services.ServiceUnavailableError = ServiceUnavailableError
        self.patch(mock.patch.dict(sys.modules, {"services": services}))

    def patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()
