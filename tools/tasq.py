# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2021 grommunio GmbH


import logging
import threading
import queue


logger = logging.getLogger("tasq")


class Task:
    QUEUED = 0  # Stored in database
    LOADED = 1  # Loaded by a TaskQ server
    RUNNING = 2  # Currently not used
    COMPLETED = 3  # Completed successfully
    ERROR = 4  # Error during execution
    CANCELLED = 5  # Cancelled before execution

    _statnames = ("QUEUED", "LOADED", "RUNNING", "COMPLETED", "ERROR", "CANCELLED")

    class Retry(Exception):
        """Raised by a command to run the task again after `delay` seconds."""
        def __init__(self, delay, message):
            super().__init__(message)
            self.delay = delay
            self.message = message

    @property
    def statename(self):
        return self._statnames[self.state] if 0 <= self.state < len(self._statnames) else "UNKNOWN"

    @property
    def done(self):
        """Whether the task is in completed state (either successful or not)."""
        return self.state >= self.COMPLETED

    def __init__(self, ID, command, params, state=LOADED, message=""):
        self.ID = ID
        self.command = command
        self.params = params
        self.state = state
        self.message = message

    def __repr__(self):
        return "<Task #{} ({}) '{}({})'>".format(self.ID, self.statename, self.command, self.params)


class Worker:
    def __init__(self, _queued=None, _finished=None):
        """Start TasQ worker.

        Omitting in- and output queues will not start the main loop,
        allowing to dispatch tasks manually.

        Parameters
        ----------
        _queued : Queue, optional
            Input queue. The default is None.
        _finished : TYPE, optional
            Output queue. The default is None.
        """
        self._queued, self._finished = _queued, _finished
        if None not in (_queued, _finished):
            self.run()
        self.__current = None

    def log(self, level, message):
        if self._finished is None:
            logger.log(logging.getLevelName(level), message)
        else:
            self._finished.put(Task(0, "control", dict(cmd="log", level=level, message=message)))

    def bump(self):
        if self._finished is not None:
            self._finished.put(Task(self.__current.ID, "control", dict(cmd="bump"), message=self.__current.message))

    def dispatch(self, task):
        from time import time
        func = self.cmap.get(task.command)
        if func is None:
            task.state = Task.ERROR
            task.message = "Unknown command '{}'".format(task.command)
        else:
            task.message = None
            try:
                start = time()
                func(self, task)
                duration = time()-start
            except Task.Retry as retry:
                task.state = Task.QUEUED
                task.message = retry.message
                task.params["notBefore"] = time()+retry.delay
                return task
            except Exception as err:
                import traceback
                from .config import Config
                self.log("ERROR", traceback.format_exc(Config["tasq"]["stackTraceDepth"]))
                task.state = Task.ERROR
                task.message = type(err).__name__+": "+" - ".join(str(arg) for arg in err.args)[:160]
        task.state = max(task.state, Task.COMPLETED)
        task.message = task.message or "Completed ({:.1f}ms)".format(1000*duration)
        return task

    def run(self):
        while True:
            self.__current = task = self._queued.get()
            self.dispatch(task)
            self._finished.put(task)
            self.__current = None

    def control(self, task):
        command = task.params.get("cmd")
        if command == "exit":
            raise SystemExit()
        else:
            raise Exception("Invalid or missing control command")

    def debug(self, task):
        command = task.params.get("cmd")
        if command == "bump":
            task.message = task.params.get("message", "Bump")
            self.bump()
            if "t" in task.params:
                import time
                time.wait(task.params["t"])
        elif command == "log":
            self.log(task.params.get("level", "INFO"), task.params.get("message", "(no message specified)"))
        elif command == "task":
            task.message = task.params.get("message", task.message)
            task.state = task.params.get("state", task.state)
        elif command == "wait":
            import time
            time.sleep(task.params.get("t", 5))
        else:
            raise Exception("Invalid or missing test command")

    def deleteFolder(self, task):
        if not {"homedir", "private", "folderID"}.issubset(task.params):
            raise Exception("Missing arguments for delFolder")
        from services import Service
        with Service("exmdb") as exmdb:
            host = task.params.get("homeserver") or exmdb.host
            client = exmdb.ExmdbQueries(host, exmdb.port, task.params["homedir"], task.params["private"])
            client.deleteFolder(task.params["homedir"], task.params["folderID"], task.params.get("clear", False))

    def _ldapSyncUser(self, user):
        from tools.ldap import downsyncObject
        result, code = downsyncObject(user)
        if code == 200:
            return {"ID": user.ID, "username": user.username, "code": 200, "message": "Synchronization successful"}
        return {"ID": user.ID, "username": user.username, "code": code, "message": result}

    def _ldapSyncImportUser(self, candidate, ldap, lang):
        from tools.ldap import importObject
        result, code = importObject(candidate, ldap, lang=lang)
        if code == 201:
            return dict(ID=result["ID"], username=result["username"], code=201, message="User created")
        return dict(username=candidate.email, code=code, message=result["message"])

    def _ldapSyncImportContact(self, candidate, ldap, orgID, domains):
        from tools.ldap import importContact
        synced, imported, failed = importContact(candidate, ldap, orgID, domains=domains)
        return [dict(ID=user.ID, username=user.username, code=201, message="Contact created") for user in imported] +\
               [dict(username=candidate.email, code=code, message=message) for message, code in failed]

    def _ldapSyncImport(self, ldap, orgID, domains, synced, lang, bump):
        syncStatus = []
        candidates = [candidate for candidate in ldap.searchUsers() if candidate.ID not in synced]
        domainnames = {domain.domainname.lower() for domain in domains}
        for candidate in candidates:
            bump()
            if candidate.type == "contact":
                syncStatus += self._ldapSyncImportContact(candidate, ldap, orgID, [domain.ID for domain in domains])
                continue
            if "@" not in candidate.email or (domainnames is not None and candidate.email.lower().split("@", 1)[1] not in domainnames):
                syncStatus.append(dict(username=candidate.email, code=400, message="Invalid domain."))
                continue
            syncStatus.append(self._ldapSyncImportUser(candidate, ldap, lang))
        return syncStatus

    def _ldapSyncGroupMembers(self, orgID, ldap):
        from tools.ldap import syncGroupMembers
        self.message = "Synchronizing group members"
        self.bump()
        status = []
        for ldapgroup in ldap.searchUsers(types=("group",)):
            add, remove = syncGroupMembers(orgID, ldapgroup, ldap)
            if None in (add, remove):
                status.append(dict(username=ldapgroup.email, code=404, message="Group not found"))
            else:
                status.append(dict(username=ldapgroup.email, code=200,
                                   message=f"{add} added to/{remove} removed from member list"
                                   if add+remove else "member list unchanged"))
        return status

    def ldapSync(self, task):
        def bump():
            nonlocal last
            if time.time()-last < updateInterval:
                return
            updateMessage()
            last = time.time()
            self.bump()

        def statusCat(code):
            return "created" if code == 201 else "synced" if code == 200 else "error"

        def updateMessage():
            task.message = "{}/{} synced".format(counts["synced"], counts["sync"])
            if counts["created"]:
                task.message += ", {} created".format(counts["created"])
            if counts["error"]:
                task.message += ", {} error{}".format(counts["error"], "" if counts["error"] == 1 else "s")

        from orm import DB
        from orm.domains import Domains, OrgParam, Orgs
        from orm.users import Aliases, Users
        from services import Service, ServiceUnavailableError
        import time

        DB.session.rollback()
        start = last = time.time()
        orgID = task.params.get("orgID")
        domainID = task.params.get("domainID")
        updateInterval = task.params.get("updateInterval", 5)
        Aliases.NTactive(False)
        Users.NTactive(False)

        domainFilter = ()
        noLdapOrgs = ()  # IDs of orgs without LDAP config override
        if domainID is not None:
            domainFilter = (Domains.ID == domainID,)
            domain = Domains.query.filter(Domains.ID == domainID).with_entities(Domains.orgID).first()
            orgIDs = [domain.orgID]
            userfilter = [Users.domainID == domainID]
        elif orgID is not None:
            orgIDs = [orgID]
            userfilter = [Users.orgID == orgID]
        else:
            noLdapOrgs = {org.ID for org in Orgs.query.with_entities(Orgs.ID)}
            ldapOrgs = set(OrgParam.ldapOrgs())
            orgIDs = ldapOrgs.union((0,))
            noLdapOrgs -= ldapOrgs
            userfilter = ()

        users = Users.query.filter(Users.externID != None, *userfilter).all()
        counts = dict(created=0, synced=0, error=0, create=0, sync=len(users))
        syncStatus = []
        synced = set()

        for user in users:
            bump()
            try:
                status = self._ldapSyncUser(user)
                syncStatus.append(status)
                counts[statusCat(status["code"])] += 1
                if status["code"] == 200:
                    synced.add(user.externID)
            except ServiceUnavailableError as err:
                syncStatus.append(dict(ID=user.ID, username=user.username, code=503, message=err.args[0]))
                counts["error"] += 1

        for orgID in orgIDs:
            ldap = Service("ldap", orgID).service()
            if task.params.get("import"):
                domains = Domains.query.filter(Domains.orgID == orgID, *domainFilter)\
                                       .with_entities(Domains.ID, Domains.domainname).all()
                if orgID == 0 and noLdapOrgs:
                    domains += Domains.query.filter(Domains.orgID.in_(noLdapOrgs))\
                                      .with_entities(Domains.ID, Domains.domainname).all()
                try:
                    status = self._ldapSyncImport(ldap, orgID, domains, synced, task.params.get("lang"), bump)
                    counts["synced"] += sum(1 for s in status if s["code"] == 200)
                    counts["created"] += sum(1 for s in status if s["code"] == 201)
                    counts["error"] += sum(1 for s in status if s["code"] not in (200, 201))
                    syncStatus += status
                except ServiceUnavailableError:
                    pass
            try:
                self._ldapSyncGroupMembers(orgID, ldap)
            except ServiceUnavailableError:
                pass
            

        Aliases.NTactive(True)
        Users.NTactive(True)


        updateMessage()
        task.message += " ({:.1f}s)".format(time.time()-start)
        task.params["result"] = syncStatus

    _deleteUserRetryDelays = (60, 300, 900, 1800) + (3600,)*20

    def deleteUser(self, task):
        """Complete the deletion of a user whose mailbox store was in use."""
        if "userID" not in task.params:
            raise Exception("Missing arguments for delUser")
        from orm import DB
        from orm.misc import TasQ
        from orm.users import Users
        from .storage import StoreError, StoreInUseError, tryRemoveUser

        def active():
            """Check (and lock) the task row, as the deletion may have been cancelled or superseded."""
            nonlocal cancelled
            if task.ID > 0:
                dbtask = TasQ.query.filter(TasQ.ID == task.ID).with_for_update().first()
                cancelled = dbtask is None or dbtask.state == Task.CANCELLED
            return not cancelled

        def attempt():
            """Try to delete the user, return the final message or None to retry."""
            DB.session.rollback()
            user = Users.query.filter(Users.ID == userID).first()
            if user is None:
                return "User already deleted"
            username = user.username
            if user.status == Users.DELETED and \
               tryRemoveUser(userID, task.params.get("deleteFiles", False), task.params.get("deleteChatUser", True), 1,
                             Users.DELETED, active):
                return "Deleted user '{}'".format(username)
            if cancelled:
                return "Cancelled"
            DB.session.rollback()
            user = Users.query.filter(Users.ID == userID).first()
            if user is None:
                return "User already deleted"
            if user.status != Users.DELETED:
                task.state = Task.CANCELLED
                return "User '{}' was restored".format(username)

        userID = task.params["userID"]
        reason = "Mailbox store is in use"
        cancelled = final = False
        try:
            task.message = attempt()
        except StoreInUseError as err:
            reason, task.message = str(err), None
        except Exception as err:
            self.log("WARNING", "Failed to delete user #{}: {}".format(userID, repr(err)))
            reason, task.message = str(err) or type(err).__name__, None
            final = isinstance(err, StoreError) and err.code == 503  # Not offered, which does not change by itself
        finally:
            DB.session.remove()
        if cancelled:
            task.state = Task.CANCELLED
        if task.message is not None:
            return
        retry = task.params.get("attempt", 0)
        if final or retry >= len(self._deleteUserRetryDelays):
            raise Exception("delete the user again: "+reason)
        task.params["attempt"] = retry+1
        raise Task.Retry(self._deleteUserRetryDelays[retry], "Retry {}/{}: {}"
                         .format(retry+1, len(self._deleteUserRetryDelays), reason))

    cmap = {"control": control, "debug": debug, "delFolder": deleteFolder, "delUser": deleteUser, "ldapSync": ldapSync}


class TasQServer:
    STOPPED = 0
    STARTING = 1
    STARTED = 2
    STOPPING = 3

    _queued = queue.Queue()
    _finished = queue.Queue()
    _state = STOPPED
    _clerk = None
    _online = True
    _active = {}
    _active_lock = threading.Lock()
    _localID = 0
    _workers = []
    _staleAfter = 3600

    @classmethod
    def _schedule(cls, task):
        """Hand task to the workers, return None if the server is stopping."""
        with cls._active_lock:
            if cls._state == cls.STOPPING:
                return None
            cls._active[task.ID] = (task, threading.Condition(cls._active_lock))
            cls._queued.put(task)
        return task

    @classmethod
    def _unload(cls, IDs):
        """Put tasks that could not be scheduled back into the database queue."""
        from orm.misc import DB, TasQ
        if IDs:
            TasQ.query.filter(TasQ.ID.in_(IDs)).update({TasQ.state: Task.QUEUED}, synchronize_session=False)
            DB.session.commit()

    @classmethod
    def create(cls, command, params, synced=True, permission=None, inline=None):
        """Create a new task.

        Parameters
        command : str
            Name of the command
        params : dict
            Command specific parameters
        synced : bool, optional
            Whether to synchronize the task with the database. The default is True.
        permission : PermissionBase, optional
            Restrict access to users with permission. The default is None.
        inline : bool, optional
            Do not execute async, but dispatch in current thread.
            If set to None, only execute inline if TasQ server is not running.
            The default is None.

        Raises
        ------
        ValueError
            Trying to create a "control" command.

        Returns
        -------
        Task
            The created task or None if synced is True and the server is not running.
        """
        if command == "control":
            raise ValueError("Cannot create control commands")
        if inline or (inline is None and not cls.running()):
            return Worker().dispatch(Task(0, command, params))
        elif cls.online() and synced:
            from orm.misc import DB, TasQ
            from time import time
            schedule = cls.running() and params.get("notBefore", 0) <= time()
            dbtask = TasQ(dict(command=command, params=params))
            dbtask.state = Task.LOADED if schedule else Task.QUEUED
            dbtask.permission = permission
            DB.session.add(dbtask)
            DB.session.commit()
            task = Task(dbtask.ID, command, params)
            if schedule and cls._schedule(task) is None:
                cls._unload([task.ID])
            return task
        else:
            if not cls.running():
                logger.warning("Added local task but TasQ server is not running")
            cls._localID -= 1
            task = Task(cls._localID, command, params)
            cls._schedule(task)
            return task

    @classmethod
    def start(cls, workers=None, online=True):
        """Start the TasQ server.

        Has no effect if the server is already running.

        If procs is None, the number of workers is defined by the
        configuration (default 1).

        Parameters
        ----------
        procs : int, optional
            Number of workers to start. The default is None.
        online : bool, optional
            Whether to run in online mode (tasks are synchronized with the database).
            The default is True.
        """
        if cls._state != cls.STOPPED:
            return
        cls._state = cls.STARTING
        import atexit
        from .config import Config
        atexit.register(cls.stop)
        conf = Config.get("tasq", {})
        workers = workers or conf.get("workers", 1)
        logger.info("Starting TasQ server with {} worker{}".format(workers, "" if workers == 1 else "s"))
        cls._workers = [threading.Thread(target=Worker, args=(cls._queued, cls._finished), name="TasQ Worker")
                        for _ in range(workers)]
        for worker in cls._workers:
            worker.start()
            logger.debug("Started worker with id "+str(worker.ident))
        cls._clerk = threading.Thread(target=cls._process)
        cls._clerk.start()
        cls._online = online
        cls.pull()
        cls._state = cls.STARTED

    @classmethod
    def stop(cls, timeout=None):
        """Stop the TasQ server.

        Parameters
        ----------
        timeout : float, optional
            Maximum number of seconds to wait for worker processes to exit. The default is None.
        """
        if not cls.running():
            return
        from datetime import datetime
        from time import time
        timeout = timeout+time() if timeout is not None else None
        logger.info("Shutting down TasQ server")
        cancelled = []
        with cls._active_lock:  # No more tasks are scheduled after this
            cls._state = cls.STOPPING
            try:
                while True:
                    cancelled.append(cls._queued.get(False))
            except queue.Empty:
                pass
        for proc in cls._workers:
            cls._queued.put(Task(0, "control", {"cmd": "exit", "dbg": "proc"}))
        with cls._active_lock:
            for task in cancelled:
                if task.ID > 0:
                    from orm.misc import DB, TasQ
                    dbtask = TasQ.query.filter(TasQ.ID == task.ID).with_for_update().first() or \
                             TasQ(dict(command=task.command, params=task.params))
                    if dbtask.state in (None, Task.QUEUED, Task.LOADED):  # Leave cancelled tasks alone
                        dbtask.state = Task.QUEUED
                        dbtask.message = "Restored on TasQ server shutdown"
                        dbtask.updated = datetime.now()
                    DB.session.commit()
                else:
                    task.state = Task.CANCELLED
                    task.message = "TasQ server in offline mode was shut down before task completed"
                tracker = cls._active.pop(task.ID, None)
                if tracker is None:
                    continue
                tracker[0].state = task.state
                tracker[0].message = task.message
                tracker[1].notify_all()
        if len(cancelled):
            logger.info("Putting {} loaded task{} back into the database"
                        .format(len(cancelled), "" if len(cancelled) == 1 else "s"))
        logger.debug("Waiting for workers to exit")
        for proc in cls._workers:
            proc.join(max(timeout-time(), 0) if timeout is not None else None)
        cls._finished.put(Task(0, "control", {"cmd": "exit", "dbg": "thread"}))
        cls._clerk.join()
        cls._state = cls.STOPPED
        logger.info("TasQ server stopped")

    @classmethod
    def online(cls):
        """Try to enable online mode.

        Has no effect if online mode is already enabled or explicitly disabled.

        Returns
        -------
        bool
            Whether the server is now in online mode
        """
        if cls._online is not None:
            return cls._online
        cls._online = True
        return cls.pull() is not None

    @classmethod
    def pull(cls):
        """Import queued tasks from the database.

        Only has an effect if the server is running and in online mode.
        """
        if not cls.running() or not cls._online:
            return 0
        from orm import DB
        from datetime import datetime
        available = DB and DB.available()
        if not available or not DB.minVersion(102):
            cls._online = None
            msg = "Database unavailable" if not available else "Schema version too old (n102 required)"
            logger.warning(msg + " - falling back to offline mode.")
            return None
        from orm.misc import TasQ
        from datetime import timedelta
        from time import time
        now = time()
        # delUser tasks are idempotent, recover those left LOADED by a process that died
        stale = (TasQ.state == Task.LOADED) & (TasQ.command == "delUser") & \
                (TasQ.updated < datetime.now()-timedelta(seconds=cls._staleAfter))
        with cls._active_lock:
            active = set(cls._active)
        waiting = [w for w in TasQ.query.filter((TasQ.state == Task.QUEUED) | stale).with_for_update().all()
                   if w.params.get("notBefore", 0) <= now and w.ID not in active]
        for w in waiting:
            if w.command == "control":
                w.state = Task.CANCELLED
                w.message = "Task dropped during import: invalid command"
            else:
                w.state = Task.LOADED
                w.message = "Imported task from database"
            w.updated = datetime.now()
        tasks = [(Task(w.ID, w.command, w.params), w) for w in waiting if w.command != "control"]
        DB.session.commit()
        unscheduled = [task.ID for task, dbtask in tasks if cls._schedule(task) is None]
        cls._unload(unscheduled)
        pulled = len(tasks)-len(unscheduled)
        if pulled:
            logger.info("Pulled {} task{} from database".format(pulled, "" if pulled == 1 else "s"))
        return pulled

    @classmethod
    def running(cls):
        """Check if the TasQ server is currently running.

        Returns
        -------
        bool
            Whether the server is running.
        """
        return cls._state in (cls.STARTED, cls.STARTING)

    @classmethod
    def queued(cls):
        """Return number of tasks waiting to be processed."""
        return cls._queued.qsize()

    @classmethod
    def workers(cls):
        """Return number of active worker processes."""
        return sum(1 for proc in cls._workers if proc.is_alive())

    @classmethod
    def wait(cls, taskID, timeout=None):
        """Wait for a task to finish.

        Returns immediately if the is not active.

        The task ID can be retrieved from the task object returned by `create`.

        Parameters
        ----------
        taskID : int
            ID of the task
        timeout : float, optional
            Maximum time (in seconds) to wait for task completion. The default is None.
        """
        with cls._active_lock:
            tracker = cls._active.get(taskID)
            if tracker is not None:
                tracker[1].wait(timeout)

    @classmethod
    def _process(cls):
        logger.debug("Clerk started")
        from datetime import datetime
        from .config import Config
        from time import time
        pollInterval = Config["tasq"].get("pollInterval", 60)
        nextPull = time()+pollInterval
        while True:
            if time() >= nextPull:
                nextPull = time()+pollInterval
                try:  # Pick up tasks queued by other processes or due for retry
                    cls.pull()
                except Exception as err:
                    logger.warning("Failed to pull tasks from database: "+repr(err))
                    cls._rollback()
            try:
                task = cls._finished.get(timeout=max(nextPull-time(), 0))
            except queue.Empty:
                continue
            if task.command == "control":
                if not task.params:
                    continue
                cmd = task.params.get("cmd")
                if cmd == "exit":
                    logger.debug("Clerk stopped")
                    return
                elif cls._online and cmd == "bump":
                    from orm.misc import DB, TasQ
                    dbtask = TasQ.query.filter(TasQ.ID == task.ID).first()
                    if dbtask is not None:
                        dbtask.message = task.message or ""
                        dbtask.updated = datetime.now()
                        DB.session.commit()
                elif cmd == "log":
                    try:
                        logger.log(logging.getLevelName(task.params.get("level", "INFO")),
                                   "<worker> "+task.params.get("message", "(no message specified)"))
                    except Exception:
                        pass
                continue
            if task.state == Task.QUEUED and (task.ID <= 0 or not cls._online):
                task.state = Task.ERROR
                task.message = "Cannot retry task in offline mode: "+task.message
            with cls._active_lock:
                tracker = cls._active.pop(task.ID, None)
                if cls._online:
                    from orm.misc import DB, TasQ
                    try:
                        dbtask = TasQ.query.filter(TasQ.ID == task.ID).with_for_update().first()
                        if dbtask is not None and task.state in (Task.QUEUED, Task.ERROR, Task.CANCELLED) and \
                           dbtask.state == Task.CANCELLED:
                            task.state = Task.CANCELLED  # Cancelled while running, keep the reason
                        elif dbtask is not None:
                            dbtask.state = task.state
                            dbtask.message = (task.message or "")[:160]
                            dbtask.updated = datetime.now()
                            dbtask.params = task.params
                        DB.session.commit()
                    except Exception as err:
                        logger.error("Failed to update task #{}: {}".format(task.ID, repr(err)))
                        cls._rollback()
                if tracker is not None:
                    tracker[0].state = task.state
                    tracker[0].message = task.message
                    tracker[1].notify_all()
            logger.debug("Task #{} {} ({})".format(task.ID, "requeued" if task.state == Task.QUEUED else "completed",
                                                   task.statename))

    @staticmethod
    def cancelUserDeletion(userID, message):
        """Cancel pending or failed background deletions of a user.

        Changes are committed with the current transaction. The user row should be
        locked first, as done by the deletion task.

        Parameters
        ----------
        userID : int
            ID of the user
        message : str
            Message to set on cancelled tasks

        Returns
        -------
        list
            Parameters of the cancelled tasks
        """
        from datetime import datetime
        from orm.misc import DB, TasQ
        if not DB.minVersion(102):
            return []
        cancelled = []
        match = '%"userID":{}'.format(int(userID))
        for dbtask in TasQ.query.filter(TasQ.command == "delUser", TasQ.state.in_((Task.QUEUED, Task.LOADED, Task.ERROR)),
                                        TasQ._params.like(match+",%") | TasQ._params.like(match+"}%"))\
                                .with_for_update():
            if dbtask.params.get("userID") == userID:
                dbtask.state = Task.CANCELLED
                dbtask.message = message
                dbtask.updated = datetime.now()
                cancelled.append(dbtask.params)
        return cancelled

    @staticmethod
    def _rollback():
        try:
            from orm import DB
            DB.session.rollback()
        except Exception:
            pass

    class mktask:
        @staticmethod
        def deleteFolder(homedir, folderID, private, clear=False, permission=None, homeserver=None):
            return TasQServer.create("delFolder", dict(homedir=homedir, folderID=folderID, private=private, clear=clear,
                                                       homeserver=homeserver.hostname if homeserver else None),
                                     permission=permission)
