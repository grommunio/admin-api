# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2020 grommunio GmbH

import ipaddress
import os
import shutil
import stat

from .misc import GenericObject
from .config import Config
from .constants import ExchangeErrors, ExmdbCodes, PropTypes

import traceback

import time

import logging
logger = logging.getLogger("storage")

_maxPathLength = 128  # Size of users.maildir and domains.homedir
_lagDelays = (0.2, 0.4, 0.6, 0.8, 1.0)  # Seconds to wait for a commit to reach the mailbox server
_notOffered = "gromox on {} is too old to create or remove stores"
_notWritable = "mailbox server {} cannot write to '{}' or a directory above it"


class StoreError(Exception):
    """An operation on a mailbox store failed.

    The `code` attribute contains the HTTP status code describing the error.
    """

    def __init__(self, message, code=500):
        super().__init__(message)
        self.code = code


class _NoAnswer(Exception):
    """A mailbox server could not be asked or did not answer.

    The `sent` attribute tells whether the request was sent, in which case it may have been carried out.
    """

    def __init__(self, message, sent=False):
        super().__init__(message)
        self.sent = sent


def storeCandidates(prefix, name):
    """Get the directories to try for the store of a user or domain.

    The store of a user is placed in <prefix>/<domain>/<local part>, the store of a domain in <prefix>/<domain>.
    "~1", "~2" etc. is appended to the name of a directory that is taken or has a special meaning.

    Parameters
    ----------
    prefix : str
        Directory containing the stores
    name : str
        Name of the user or domain

    Returns
    -------
    list
        Directories in the order to try
    """
    *parents, leaf = reversed(name.split("@"))
    parent = os.path.join(os.path.normpath(prefix), *parents)
    suffixes = ["~"+str(number) for number in range(1, 21)]
    if leaf not in ("", ".", ".."):
        suffixes.insert(0, "")
    return [os.path.join(parent, leaf+suffix) for suffix in suffixes]


def nestedDirs(first, second):
    """Check whether two directories are the same or one of them contains the other."""
    first, second = (os.path.join(os.path.normpath(path), "") for path in (first, second))
    return first.startswith(second) or second.startswith(first)


def repairPermissions(path):
    """Make the directories above a mailbox directory writable for the mailbox server.

    Only directories on this host below userPrefix or domainPrefix are changed, and only those of the current
    user unless it is root. Symbolic links below the prefix are not followed.

    Parameters
    ----------
    path : str
        Mailbox directory

    Returns
    -------
    bool
        Whether a permission was changed
    """
    path = os.path.normpath(path)
    uid = os.geteuid()
    gid = Config["options"].get("fileGid")
    changed = False
    for prefix in (Config["options"]["userPrefix"], Config["options"]["domainPrefix"]):
        current = os.path.normpath(prefix)
        if not path.startswith(os.path.join(current, "")):
            continue
        names = os.path.dirname(path)[len(current):].strip(os.sep)
        try:
            parent = os.open(current, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            continue
        try:
            for name in names.split(os.sep) if names else ():
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                os.close(parent)
                parent, current = fd, os.path.join(current, name)
                status = os.fstat(fd)
                if gid is not None and (uid == 0 or status.st_uid == uid) and not status.st_mode & stat.S_IWGRP:
                    try:
                        shutil.chown(fd, group=gid)
                    except (LookupError, OSError):
                        continue
                    os.fchmod(fd, stat.S_IMODE(status.st_mode) | stat.S_IWGRP)
                    logger.warning(f"Added group write permission to '{current}' for the mailbox server")
                    changed = True
        except OSError:
            pass
        finally:
            os.close(parent)
    return changed


def storeService():
    """Get the exmdb service for store management requests.

    Raises
    ------
    StoreError
        The service is not available or does not provide the requests

    Returns
    -------
    services.exmdb.ExmdbService
        exmdb service
    """
    from services import Service, ServiceUnavailableError
    try:
        exmdb = Service("exmdb").service()
        if not exmdb.storeRpc:
            raise StoreError("python3-pyexmdb >= 1.12 required", 503)
    except ServiceUnavailableError as err:
        raise StoreError(err.args[0], 503)
    return exmdb


def _storeRequest(exmdb, name, host, path, private, lag, lagResults):
    """Send createStore or deleteStore to a mailbox server and return its result.

    The server looks the directory up in the database, where a commit made right before may not have arrived
    yet. A result in `lagResults` is asked for again as long as `lag` provides a time to wait.
    """
    while True:
        result = None
        try:
            client = exmdb.ExmdbQueries(host, exmdb.port, path, private)
        except exmdb.ExmdbError as err:
            code = getattr(err, "code", None)
            if code == ExmdbCodes.ACCESS_DENY:
                raise _NoAnswer(f"exmdb on {host} does not accept connections from this host, check exmdb_hosts_allow there")
            if code != ExmdbCodes.MISCONFIG_PREFIX:
                raise _NoAnswer(f"exmdb on {host} port {exmdb.port} is not available: {err}")
        else:
            try:
                result = getattr(client, name)(path)
            except exmdb.ExmdbError as err:
                raise _NoAnswer(f"mailbox server {host} did not answer the request for '{path}': {err}", sent=True)
            if result not in lagResults:
                return result
        delay = next(lag, None)
        if delay is None:
            if result is None:
                raise StoreError(f"mailbox server {host} does not serve '{path}'")
            return result
        time.sleep(delay)


def _createStore(exmdb, host, path, private):
    """Have a mailbox server create a store, return False if the directory is taken."""
    queries = exmdb.ExmdbQueries
    lag = iter(_lagDelays)
    repaired = False
    while True:
        try:
            result = _storeRequest(exmdb, "createStore", host, path, private, lag, (queries.EC_NOT_FOUND,))
        except _NoAnswer as err:
            raise StoreError(str(err), 503)
        if result != queries.EC_STORAGE_ACCESS_DENIED or repaired or not repairPermissions(path):
            break
        repaired = True
    if result == queries.EC_SUCCESS:
        return True
    if result == queries.EC_DUPLICATE_NAME:
        return False
    if result == queries.EC_NOT_SUPPORTED:
        raise StoreError(_notOffered.format(host), 503)
    if result == queries.EC_BUSY:
        raise StoreError(f"mailbox server {host} is busy with '{path}', try again later", 503)
    if result == queries.EC_STORAGE_ACCESS_DENIED:
        raise StoreError(_notWritable.format(host, path))
    if result == queries.EC_ACCESS_DENIED:
        raise StoreError(f"mailbox server {host} refused to create '{path}', see the gromox log there")
    raise StoreError(f"mailbox server {host} did not create '{path}': {ExchangeErrors.lookup(result, hex(result))}")


def setDefaultPortrait(user):
    """Store the default portrait as photo of a user.

    gromox reads the photo from a named property of the mailbox store.
    Failures are only logged.

    Parameters
    ----------
    user : orm.users.Users
        User with a mailbox store
    """
    from services import Service
    try:
        with open(os.path.join(Config["options"]["dataPath"], Config["options"]["portrait"]), "rb") as file:
            portrait = file.read()
        with Service("exmdb") as exmdb:
            client = exmdb.user(user)
            photo = client.resolveNamedProperties(True, [exmdb.PropertyName(exmdb.GUID.PSETID_GROMOX, "photo")])[0]
            if not photo:
                raise ValueError("property name not resolved")
            if client.setStoreProperties(0, [exmdb.TaggedPropval(photo << 16 | PropTypes.BINARY, portrait)]):
                raise ValueError("property not accepted")
    except FileNotFoundError:
        pass
    except Exception as err:
        logger.warning(f"Could not set the default portrait of '{user.username}': {err}")


class StoreSetup:
    """Creation of the store of a user or domain.

    Invocation of the run() method assigns a directory that is not in use to the object and has its mailbox
    server create the store there. The server looks the directory up in the database, so the object is committed
    beforehand.

    If everything went well, the `success` attribute is set to True.
    Otherwise the `error` attribute contains a short error description and the `errorCode` attribute is set to an
    appropriate HTTP status code. The object may have been committed and is to be removed by the caller.
    """

    def __init__(self, obj, session, prefix, name, attribute, private):
        """Initialize store setup.

        Parameters
        ----------
        obj : orm.users.Users or orm.domains.Domains
            Object to create the store of, which must have been flushed
        session : sqlalchemy.orm.Session
            Database session of the object
        prefix : str
            Directory to place the store in
        name : str
            Name of the object
        attribute : str
            Attribute of the object the directory is assigned to
        private : bool
            Whether it is the store of a user, not the public store of a domain
        """
        self.obj = obj
        self.session = session
        self.prefix = prefix
        self.name = name
        self.attribute = attribute
        self.private = private

        self.success = False
        self.error = self.errorCode = None

    @staticmethod
    def taken(path):
        """Check whether a directory is assigned to a user or domain."""
        from orm.domains import Domains
        from orm.users import Users
        return Users.query.filter(Users.maildir == path).count() > 0 or \
            Domains.query.filter(Domains.homedir == path).count() > 0

    def create(self):
        """Assign a directory and create the store.

        Raises
        ------
        StoreError
            The store could not be created
        """
        if nestedDirs(Config["options"]["userPrefix"], Config["options"]["domainPrefix"]):
            raise StoreError("userPrefix and domainPrefix must not overlap")
        exmdb = storeService()
        host = self.obj.homeserver.hostname if self.obj.homeserver is not None else exmdb.host
        for path in storeCandidates(self.prefix, self.name):
            if len(path) > _maxPathLength:
                raise StoreError(f"directory '{path}' is longer than {_maxPathLength} characters", 400)
            if self.taken(path):
                continue
            setattr(self.obj, self.attribute, path)
            self.session.commit()
            if _createStore(exmdb, host, path, self.private):
                return
        raise StoreError(f"no unused directory found for '{self.name}'")

    def run(self):
        """Run store creation."""
        try:
            self.create()
            self.success = True
        except StoreError as err:
            logger.error(f"Could not create the store of '{self.name}': {err}")
            self.error, self.errorCode = str(err), err.code
        except Exception:
            logger.error(traceback.format_exc())
            self.error, self.errorCode = "Unknown error", 500


class DomainSetup(StoreSetup):
    """Creation of the public store of a domain, see StoreSetup."""

    def __init__(self, domain, session, prefix):
        """Initialize store setup.

        Parameters
        ----------
        domain : orm.domains.Domains
            Domain to create the store of
        session : sqlalchemy.orm.Session
            Database session of the domain
        prefix : str
            Directory to place the store in
        """
        super().__init__(domain, session, prefix, domain.domainname, "homedir", False)


class UserSetup(StoreSetup):
    """Creation of the store of a user, see StoreSetup."""

    def __init__(self, user, session, prefix):
        """Initialize store setup.

        Parameters
        ----------
        user : orm.users.Users
            User to create the store of
        session : sqlalchemy.orm.Session
            Database session of the user
        prefix : str
            Directory to place the store in
        """
        super().__init__(user, session, prefix, user.username, "maildir", True)

    def run(self):
        """Run store creation and set the default portrait."""
        super().run()
        if self.success:
            setDefaultPortrait(self.obj)


def isLoopback(host):
    """Check whether a host name or address designates the local machine."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def midbUnload(maildir, hostname=None, unreachable=None):
    """Ask midb to drop its cache of a mailbox.

    midb keeps a notification subscription on every mailbox it has loaded
    (i.e. after IMAP or POP3 access) for up to midb_cache_interval, which keeps
    exmdb from unloading the store.

    Parameters
    ----------
    maildir : str
        Mailbox directory
    hostname : str, optional
        Name of the homeserver of the mailbox. The default is None.
    unreachable : dict, optional
        Reasons why services could not be asked before, by (host, port). These are not tried again, and
        the ones that cannot be asked are added. The default is None, trying every service.

    Returns
    -------
    bool
        Whether midb unloaded the mailbox.
    """
    import socket
    options = Config["options"]
    midbHost, midbPort = options.get("midbHost", "::1"), int(options.get("midbPort", 5555))
    hosts = (hostname, midbHost) if hostname and hostname != midbHost else (midbHost,)
    for target in [(host, midbPort) for host in hosts]:
        if unreachable is not None and target in unreachable:
            continue
        try:
            with socket.create_connection(target, timeout=2) as sock, sock.makefile("rwb") as conn:
                banner = conn.readline()
                if banner.startswith(b"OK"):
                    conn.write(b"X-UNLD "+maildir.encode()+b"\r\n")
                    conn.flush()
                    return conn.readline().startswith(b"TRUE")
            reason = banner.decode(errors="replace").strip() or "connection closed"
        except OSError as err:
            reason = str(err)
        logger.debug("midb on {} port {} cannot be asked to unload mailboxes: {}".format(*target, reason))
        if unreachable is not None:
            unreachable[target] = reason
    return False


def unloadStore(maildir, hostname=None, attempts=3, delay=1):
    """Unload a mailbox store from exmdb.

    exmdb refuses to unload a store while clients still hold it (open tables,
    notification subscriptions), reporting a "Dispatch error". The unload is
    therefore retried a few times, asking midb to release the store first.

    If exmdb on this host cannot be reached, it cannot hold the store either and
    the store is considered unloaded. An unreachable exmdb on another host might
    still hold it.

    Parameters
    ----------
    maildir : str
        Directory of the store, must belong to an existing user
    hostname : str, optional
        exmdb host. The default is None, using the configured exmdbHost.
    attempts : int, optional
        Number of unload attempts. The default is 3.
    delay : float, optional
        Seconds to wait between attempts. The default is 1.

    Returns
    -------
    bool
        False if the store is (possibly) still in use, True otherwise.
    """
    from services import Service
    for attempt in range(attempts):
        if attempt:
            time.sleep(delay)
        midbUnload(maildir, hostname)
        with Service("exmdb", errors=Service.SUPPRESS_INOP) as exmdb:
            host = hostname or exmdb.host
            try:
                exmdb.ExmdbQueries(host, exmdb.port, maildir, True).unloadStore(maildir)
                return True
            except exmdb.ConnectionError as err:
                logger.warning(f"Could not unload store '{maildir}': {err}")
                return isLoopback(host)
            except exmdb.ExmdbError as err:
                logger.info(f"Failed to unload store '{maildir}' ({attempt+1}/{attempts}): {err}")
                continue
        logger.warning(f"Could not unload store '{maildir}': exmdb service not available")
        return isLoopback(hostname or Config["options"].get("exmdbHost", "::1"))
    return False


class StoreInUseError(Exception):
    """A mailbox store is in use or its server does not answer.

    The `touched` attribute tells whether the server may have removed the store or parts of it.
    """

    def __init__(self, message, touched=False):
        super().__init__(message)
        self.touched = touched


def removeStore(path, hostname=None, private=True, attempts=1, lag=None, unreachable=None):
    """Have a mailbox server remove a store.

    The server only removes the store of a user or domain that is marked as deleted, and only while no client
    holds it. midb is asked to release the store of a user first.

    Parameters
    ----------
    path : str
        Directory of the store, as stored in the database
    hostname : str, optional
        Name of the homeserver. The default is None, using the configured exmdbHost.
    private : bool, optional
        Whether it is the store of a user, not the public store of a domain. The default is True.
    attempts : int, optional
        Number of attempts while the store is in use. The default is 1.
    lag : Iterator, optional
        Seconds to wait while the server does not know yet that the user or domain is marked as deleted.
        The default is None, waiting up to 3 seconds.
    unreachable : dict, optional
        See midbUnload. The default is None.

    Raises
    ------
    StoreInUseError
        The store is in use or the server does not answer, the removal can be tried again later
    StoreError
        The store cannot be removed
    """
    exmdb = storeService()
    queries = exmdb.ExmdbQueries
    host = hostname or exmdb.host
    if unreachable is not None and (host, exmdb.port) in unreachable:
        raise StoreInUseError(unreachable[host, exmdb.port])
    lag = iter(_lagDelays) if lag is None else lag
    attempt, repaired = 1, False
    while True:
        if private:  # midb does not load public stores
            midbUnload(path, hostname, unreachable)
        try:
            result = _storeRequest(exmdb, "deleteStore", host, path, private, lag,
                                   (queries.EC_ACCESS_DENIED, queries.EC_NOT_FOUND))
        except _NoAnswer as err:
            if unreachable is not None and not err.sent:
                unreachable[host, exmdb.port] = str(err)
            raise StoreInUseError(str(err), err.sent)
        if result == queries.EC_BUSY and attempt < attempts:
            attempt += 1
            time.sleep(1)
        elif result == queries.EC_STORAGE_ACCESS_DENIED and not repaired and repairPermissions(path):
            repaired = True
        else:
            break
    if result == queries.EC_SUCCESS:
        return
    if result == queries.EC_BUSY:
        raise StoreInUseError("Mailbox store is in use")
    if result == queries.EC_WARN_WITH_ERRORS:
        raise StoreInUseError(f"mailbox server {host} could not remove all files of '{path}'", True)
    if result == queries.EC_NOT_SUPPORTED:
        raise StoreError(_notOffered.format(host), 503)
    if result == queries.EC_STORAGE_ACCESS_DENIED:
        raise StoreError(_notWritable.format(host, path))
    if result in (queries.EC_INVALID_PARAM, queries.EC_ACCESS_DENIED):
        raise StoreError(f"mailbox server {host} refused to remove '{path}', see the gromox log there")
    raise StoreError(f"mailbox server {host} did not remove '{path}': {ExchangeErrors.lookup(result, hex(result))}")


def removeStores(stores, removed):
    """Have the mailbox servers remove the stores of a domain that was marked as deleted.

    Each store is tried once. The servers are given time to see the domain as deleted only once, and a
    server that cannot be reached is not asked again.

    The public store is removed last and only if the stores of all users are gone, so that a domain which is
    taken back into use still has it.

    Parameters
    ----------
    stores : Iterable
        (path, hostname, private) tuples of the stores, see removeStore
    removed : callable
        Called with the path of each store right after it was removed or may have been removed

    Returns
    -------
    list
        (path, reason) tuples of the stores that could not be removed
    """
    lag = iter(_lagDelays)
    unreachable = {}
    failed = []
    for path, hostname, private in sorted(stores, key=lambda store: not store[2]):
        if failed and not private:
            failed.append((path, "kept until the stores of all users are removed"))
            continue
        try:
            removeStore(path, hostname, private, lag=lag, unreachable=unreachable)
        except (StoreError, StoreInUseError) as err:
            logger.warning(f"Could not remove store '{path}': {err}")
            failed.append((path, str(err)))
            if not getattr(err, "touched", False):
                continue
        except BaseException:  # Interrupted, the server may still carry the request out
            removed(path)
            raise
        removed(path)
    return failed


def tryRemoveUser(userID, deleteFiles=False, deleteChatUser=True, attempts=3, status=None, check=None):
    """Delete a user if its mailbox store can be unloaded or removed.

    The store must be unloaded while the user still exists: exmdb only accepts
    connections for directories found in the `users` table, and gromox clients
    cannot release their hold on a store (notification subscriptions) once the
    user is gone, pinning it until gromox-http is restarted.

    To remove the files, the mailbox server is asked to remove the store, see
    removeStore. The user is deleted afterwards and stays marked as deleted if
    that fails, so that the deletion can be repeated.

    The user row is locked for the duration, serializing concurrent deletions.
    This includes the time the server needs to remove the files.

    Parameters
    ----------
    userID : int
        ID of the user to delete
    deleteFiles : bool, optional
        Whether to remove the mailbox store. The default is False.
    deleteChatUser : bool, optional
        Whether to permanently delete the chat user. The default is True.
    attempts : int, optional
        Number of attempts while the store is in use. The default is 3.
    status : int, optional
        Only delete the user if it has this status. The default is None.
    check : callable, optional
        Called after locking the user, the user is only deleted if it returns True. The default is None.

    Raises
    ------
    StoreInUseError
        The store is in use, its server does not answer or the user could not be deleted after its store was removed
    StoreError
        The store cannot be removed

    Returns
    -------
    bool
        True if the user was deleted or does not exist anymore, False if the user does not have the requested
        status or is not marked as deleted although its store is to be removed.
    """
    from orm import DB
    from orm.users import Users
    DB.session.rollback()  # Fresh snapshot, a locking read of a row changed since the last read fails otherwise
    user = Users.query.filter(Users.ID == userID).with_for_update().populate_existing().first()
    if user is None:
        DB.session.rollback()
        return True
    if status is not None and user.status != status or check is not None and not check():
        DB.session.rollback()
        return False
    # The superuser is never deleted, so its store stays
    maildir = user.maildir if user.status != Users.CONTACT and user.ID != 0 else ""
    hostname = user.homeserver.hostname if user.homeserver is not None else None
    removed = False
    try:
        if maildir and deleteFiles:
            if user.status != Users.DELETED:
                DB.session.rollback()
                return False
            removeStore(maildir, hostname, attempts=attempts)
            removed = True
        elif maildir and not unloadStore(maildir, hostname, attempts):
            raise StoreInUseError("Mailbox store is in use")
        user.delete(deleteChatUser)
        DB.session.commit()
    except Exception as err:
        DB.session.rollback()
        if removed:
            reason = str(err).partition("\n")[0] or type(err).__name__  # Without the statement of a database error
            raise StoreInUseError(f"the mailbox store was removed, but the user could not be deleted: {reason}", True)
        raise
    return True


def _markDeleted(userID):
    """Mark a user with a mailbox store as deleted, return the previous status or None if it was not changed."""
    from orm import DB
    from orm.users import Users
    DB.session.rollback()
    user = Users.query.filter(Users.ID == userID).with_for_update().populate_existing().first()
    previous = None
    if user is not None and user.ID != 0 and user.maildir and user.status not in (Users.DELETED, Users.CONTACT):
        try:
            storeService()  # Fail before the user is changed
        except StoreError:
            DB.session.rollback()
            raise
        previous = user.status
        user.status = Users.DELETED
    DB.session.commit()
    return previous


def _restoreStatus(userID, status):
    """Take back the mark set by _markDeleted, unless the status was changed in the meantime."""
    from orm import DB
    from orm.users import Users
    if status is None:
        return
    DB.session.rollback()
    user = Users.query.filter(Users.ID == userID).with_for_update().populate_existing().first()
    if user is not None and user.status == Users.DELETED:
        # Not through status, which asks the mailbox server and checks the license
        user.addressStatus = user.addressStatus & ~Users.USER_MASK | status
    DB.session.commit()


def removeUser(userID, deleteFiles=False, deleteChatUser=True, attempts=3, permission=None):
    """Delete a user, deferring the deletion while its mailbox store is in use.

    If the store cannot be unloaded or removed, the user is marked
    as deleted, which stops logins and mail delivery, and a background task
    completes the deletion once the clients have released the store or its
    server answers again.

    If the store is to be removed, the user is marked as deleted beforehand,
    because the mailbox server only removes the stores of deleted users. The
    mark is taken back if the server refuses, or if the store is intact and
    the deletion cannot be deferred.

    Parameters
    ----------
    userID : int
        ID of the user to delete
    deleteFiles : bool, optional
        Whether to remove the mailbox store. The default is False.
    deleteChatUser : bool, optional
        Whether to permanently delete the chat user. The default is True.
    attempts : int, optional
        Number of attempts while the store is in use. The default is 3.
    permission : PermissionBase, optional
        Permission required to access the background task. The default is None.

    Raises
    ------
    StoreInUseError
        The store is in use or its server does not answer, and no background task can be created.
    StoreError
        The store cannot be removed, or the user was changed while it was being deleted

    Returns
    -------
    tools.tasq.Task
        Background task completing the deletion with the reason as message, or None if the user was deleted.
    """
    def notDeferred():
        if inUse.touched:
            return StoreInUseError(f"{inUse}, user remains marked as deleted, delete it again", True)
        return StoreInUseError(f"{inUse}, try again later")

    previous = _markDeleted(userID) if deleteFiles else None
    try:
        if tryRemoveUser(userID, deleteFiles, deleteChatUser, attempts):
            return None
    except StoreInUseError as err:
        inUse = err
    except Exception:
        _restoreStatus(userID, previous)
        raise
    else:
        raise StoreError("the user was changed while it was being deleted", 409)
    from orm import DB
    from orm.users import Users
    from services import Service
    from .tasq import TasQServer, Worker
    try:
        if Config["tasq"].get("disabled", False) or not TasQServer.online():
            raise notDeferred()
        DB.session.rollback()
        user = Users.query.filter(Users.ID == userID).with_for_update().first()
        if user is None:
            DB.session.rollback()
            return None
        cancelled = TasQServer.cancelUserDeletion(userID, "Superseded by a new deletion")
        try:
            chatActive = any(params.get("chatActive") for params in cancelled) or user.chat
        except Exception:
            chatActive = False
        chatUser = GenericObject(chatID=user.chatID)
        user.status = Users.DELETED  # Committed together with the task
        params = dict(userID=userID, deleteFiles=deleteFiles, deleteChatUser=deleteChatUser, chatActive=chatActive,
                      notBefore=time.time()+Worker._deleteUserRetryDelays[0])
        task = TasQServer.create("delUser", params, permission=permission, inline=False)
        if task.ID <= 0:
            raise notDeferred()
    except BaseException:
        # Nothing completes the deletion, so a user whose store is intact must not stay marked as deleted
        DB.session.rollback()
        if not inUse.touched:
            _restoreStatus(userID, previous)
        raise
    task.message = str(inUse)
    if chatActive:
        with Service("chat", errors=Service.SUPPRESS_ALL) as chat:
            chat.activateUser(chatUser, False)
    return task


def requireStore(user):
    """Check that the mailbox store of a user marked as deleted still exists.

    A deletion that was not completed may have removed it. The store properties are requested, which fails
    with a dispatch error if the store cannot be opened.

    Parameters
    ----------
    user : orm.users.Users
        User to restore, nothing is asked if it has no store

    Raises
    ------
    ValueError
        The server cannot open the store
    services.ServiceUnavailableError
        The server could not be asked
    """
    from services import Service, ServiceUnavailableError
    if not user.maildir:
        return
    exmdb = Service("exmdb").service()
    try:
        host = user.homeserver.hostname if user.homeserver is not None else exmdb.host
        exmdb.ExmdbQueries(host, exmdb.port, user.maildir, True).getAllStoreProperties(user.maildir)
    except ServiceUnavailableError as err:
        reason = err.args[0]
    except exmdb.ExmdbError as err:
        if getattr(err, "code", None) == ExmdbCodes.DISPATCH_ERROR:
            raise ValueError(f"{host} cannot open the mailbox store of the user, it may have been removed")
        reason = f"exmdb on {host} port {exmdb.port} is not available: {err}"
    else:
        return
    raise ServiceUnavailableError("Mailbox store cannot be checked: "+reason)
