# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 grommunio GmbH

"""Tests for the out-of-office conversions, no database or exmdb required.

Run from the source root: python3 -m unittest discover tests
"""

import os
import sys
import time
import types
import unittest

from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools import oof
from tools.constants import ExchangeErrors, PropTypes

COMPLETE = {"state": 2, "externalAudience": 1,
            "startTime": "2026-12-24 08:00:00", "endTime": "2027-01-02 18:30:00",
            "internalSubject": "Out of office", "internalReply": "<p>Back in January</p>",
            "externalSubject": "Abwesend", "externalReply": "<p>Im Januar zurück</p>"}
UNSET = {"state": 0, "externalAudience": 0}


def propvals(props):
    return [types.SimpleNamespace(tag=tag, val=val) for tag, val in props]


class _Undecodable:
    """Stand-in for a pyexmdb.TaggedPropval, which decodes a string when it is accessed."""
    tag = oof.ECOUTOFOFFICEMSG

    @property
    def val(self):
        return b"Gr\xfc\xdfe".decode()


class Conversion(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"TZ": "CET-1CEST,M3.5.0,M10.5.0/3"})
        patcher.start()
        time.tzset()
        self.addCleanup(time.tzset)
        self.addCleanup(patcher.stop)

    def test_roundtrip(self):
        self.assertEqual(oof.fromProps(propvals(oof.toProps(COMPLETE))), COMPLETE)

    def test_times(self):
        for local, timestamp in (("2026-12-24 08:00:00", 1798095600), ("2027-07-01 12:30:00", 1814437800)):
            with self.subTest(local=local):
                filetime = (timestamp+11644473600)*10**7
                props = dict(oof.toProps({"state": 2, "startTime": local, "endTime": local}))
                self.assertEqual(props[oof.ECOUTOFOFFICEFROM], filetime)
                self.assertEqual(props[oof.ECOUTOFOFFICEUNTIL], filetime)
                props = propvals(((oof.ECOUTOFOFFICE, 2), (oof.ECOUTOFOFFICEUNTIL, filetime)))
                self.assertEqual(oof.fromProps(props), {"state": 2, "externalAudience": 0, "endTime": local})

    def test_unset(self):
        errors = propvals((tag & 0xFFFF0000 | PropTypes.ERROR, ExchangeErrors.ecNotFound) for tag in oof.TAGS)
        self.assertEqual(oof.fromProps(errors), UNSET)
        self.assertEqual(oof.fromProps([]), UNSET)

    def test_external_audience(self):
        for audience, allow, known in ((0, 0, 0), (1, 1, 1), (2, 1, 0)):
            with self.subTest(audience=audience):
                self.assertEqual(oof.toProps({"externalAudience": audience})[:2],
                                 [(oof.ECEXTERNALAUDIENCE, known), (oof.ECALLOWEXTERNAL, allow)])
                props = propvals(((oof.ECALLOWEXTERNAL, allow), (oof.ECEXTERNALAUDIENCE, known)))
                self.assertEqual(oof.fromProps(props)["externalAudience"], audience)
        self.assertEqual(oof.fromProps(propvals(((oof.ECEXTERNALAUDIENCE, 1),))), UNSET)

    def test_unscheduled(self):
        props = dict(oof.toProps(COMPLETE))
        props[oof.ECOUTOFOFFICE] = 1
        data = oof.fromProps(propvals(props.items()))
        self.assertNotIn("startTime", data)
        self.assertNotIn("endTime", data)

    def test_undecodable(self):
        props = propvals(((oof.ECOUTOFOFFICE, 1), (oof.ECOUTOFOFFICESUBJECT, "Subject")))+[_Undecodable()]
        with self.assertLogs("oof", "WARNING"):
            self.assertEqual(oof.fromProps(props), {"state": 1, "externalAudience": 0, "internalSubject": "Subject"})

    def test_state_last(self):
        self.assertEqual([tag for tag, value in oof.toProps(COMPLETE)],
                         [oof.ECOUTOFOFFICEMSG, oof.ECOUTOFOFFICESUBJECT, oof.ECEXTERNALREPLY, oof.ECEXTERNALSUBJECT,
                          oof.ECOUTOFOFFICEFROM, oof.ECOUTOFOFFICEUNTIL, oof.ECEXTERNALAUDIENCE, oof.ECALLOWEXTERNAL,
                          oof.ECOUTOFOFFICE])

    def test_schedule_requires_times(self):
        for data in ({"state": 2}, {"state": 2, "startTime": None, "endTime": None},
                     {"state": 2, "startTime": "2026-12-24 08:00:00"}):
            with self.subTest(data=data):
                self.assertRaises(ValueError, oof.toProps, data)

    def test_replies(self):
        for data, reply, subject in (({"internalReply": "text", "internalSubject": "subject"}, "text", "subject"),
                                     ({"internalReply": "text"}, "text", ""),
                                     ({"internalReply": None, "internalSubject": "two\r\nlines"}, "", "two lines"),
                                     ({}, None, None)):
            with self.subTest(data=data):
                props = dict(oof.toProps(data))
                self.assertEqual((props.get(oof.ECOUTOFOFFICEMSG), props.get(oof.ECOUTOFOFFICESUBJECT)), (reply, subject))

    def test_invalid(self):
        for data in ({"startTime": "tomorrow"}, {"startTime": "1500-01-01 00:00:00"}, {"state": "on"}, {"state": -1},
                     {"internalReply": "cut \ud83d"}, {"externalSubject": "cut\x00off"}):
            with self.subTest(data=data):
                self.assertRaises(ValueError, oof.toProps, data)


if __name__ == "__main__":
    unittest.main()
