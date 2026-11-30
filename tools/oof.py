# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 grommunio GmbH

"""Conversion between the out-of-office state of the API and the autoreply properties of exmdb."""

import logging
import time

from datetime import datetime

from .rop import ntTime, nxTime

logger = logging.getLogger("oof")


class Oof:
    ECOUTOFOFFICE = 0x67600003
    ECOUTOFOFFICEMSG = 0x6761001F
    ECOUTOFOFFICESUBJECT = 0x6762001F
    ECOUTOFOFFICEFROM = 0x67630040
    ECOUTOFOFFICEUNTIL = 0x67640040
    ECALLOWEXTERNAL = 0x6765000B
    ECEXTERNALAUDIENCE = 0x6766000B
    ECEXTERNALREPLY = 0x6767001F
    ECEXTERNALSUBJECT = 0x6768001F

    TAGS = (ECOUTOFOFFICE, ECALLOWEXTERNAL, ECEXTERNALAUDIENCE, ECOUTOFOFFICEFROM, ECOUTOFOFFICEUNTIL,
            ECOUTOFOFFICESUBJECT, ECOUTOFOFFICEMSG, ECEXTERNALSUBJECT, ECEXTERNALREPLY)

    _timeFormat = "%Y-%m-%d %H:%M:%S"
    _times = (("startTime", ECOUTOFOFFICEFROM), ("endTime", ECOUTOFOFFICEUNTIL))
    _replies = (("internalSubject", ECOUTOFOFFICESUBJECT, "internalReply", ECOUTOFOFFICEMSG),
                ("externalSubject", ECEXTERNALSUBJECT, "externalReply", ECEXTERNALREPLY))


    @classmethod
    def fromAutoreplyProps(cls, propvals):
        """Convert autoreply properties to the out-of-office state of the API.

        exmdb reports a property that is not set as an entry of type error, which has a different tag.
        Only complete tags are evaluated, so these entries are skipped. A reply or subject that is not
        valid UTF-8 is left out.

        Parameters
        ----------
        propvals : Iterable
            Properties as returned by exmdb

        Returns
        -------
        dict
            Out-of-office state
        """
        props = {}
        for propval in propvals:
            try:
                props[propval.tag] = propval.val  # Strings are decoded on access
            except UnicodeDecodeError:
                logger.warning("Out-of-office property 0x{:08x} is not valid UTF-8 and left out".format(propval.tag))
        data = {"state": props.get(cls.ECOUTOFOFFICE, 0),
                "externalAudience": 0 if not props.get(cls.ECALLOWEXTERNAL) else 1 if props.get(cls.ECEXTERNALAUDIENCE) else 2}
        if data["state"] == 2:  # Times cannot be removed and are meaningless unless scheduled
            for name, tag in cls._times:
                try:
                    data[name] = datetime.fromtimestamp(nxTime(props[tag])).strftime(cls._timeFormat)
                except (KeyError, OSError, OverflowError, ValueError):
                    pass
        for subject, subjectTag, reply, replyTag in cls._replies:
            if props.get(subjectTag):
                data[subject] = props[subjectTag]
            if replyTag in props:
                data[reply] = props[replyTag]
        return data

    def _text(value):
        """Get the text to store for a reply or subject."""
        text = str(value or "")
        text.encode()  # Fails for a lone surrogate
        if "\0" in text:
            raise ValueError("Text contains a NUL character")
        return text

    @classmethod
    def toAutoreplyProps(cls, data):
        """Convert the out-of-office state of the API to autoreply properties.

        State and external audience are always written, everything else only if `data` contains it.
        A reply is written together with its subject, which is cleared if none is given.

        The server stores the properties in the given order and stops at the first one that fails. The state
        comes last, so that an absence is not enabled with replies or times that were not stored.

        Parameters
        ----------
        data : dict
            Out-of-office state

        Raises
        ------
        ValueError
            A value cannot be converted or stored, or a time of a scheduled absence is missing

        Returns
        -------
        list
            (tag, value) tuples of the properties to write
        """
        props = []
        for subject, subjectTag, reply, replyTag in cls._replies:
            if reply in data:
                props.append((replyTag, cls._text(data[reply])))
            if reply in data or subject in data:
                # The subject becomes a header line of the reply
                props.append((subjectTag, " ".join(cls._text(data.get(subject)).splitlines())))
        try:
            state = int(data.get("state", 0))
            audience = int(data.get("externalAudience", 0))
            times = [(tag, ntTime(int(time.mktime(datetime.strptime(data[name], cls._timeFormat).timetuple()))))
                    for name, tag in cls._times if data.get(name) is not None]
        except (OverflowError, TypeError) as err:
            raise ValueError(*err.args)
        if state == 2 and len(times) < len(cls._times):  # The server would apply the times of an earlier absence
            raise ValueError("A scheduled absence requires startTime and endTime")
        if state < 0 or any(value < 0 for tag, value in times):  # Cannot be stored, e.g. a time before 1601
            raise ValueError("Value out of range")
        return props+times+[(cls.ECEXTERNALAUDIENCE, int(audience == 1)), (cls.ECALLOWEXTERNAL, int(audience != 0)),
                            (cls.ECOUTOFOFFICE, state)]
