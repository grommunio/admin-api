# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2020-2021 grommunio GmbH

from . import DB, OptionalC, OptionalNC, NotifyTable, logger
from services import Service
from tools import formats
from tools.constants import PropTags, PropTypes
from tools.DataModel import DataModel, Id, Text, Int, BoolP, RefProp, Bool, Date
from tools.DataModel import InvalidAttributeError, MismatchROError, MissingRequiredAttributeError
from tools.rop import nxTime
from api.security import usersInPermissionScope

from sqlalchemy import Column, ForeignKey, event, func, inspect, select
from sqlalchemy.dialects.mysql import ENUM, INTEGER, TEXT, TIMESTAMP, TINYINT, VARBINARY, VARCHAR
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import column_property, object_session, relationship, selectinload, validates

from passlib.hash import sha512_crypt, bcrypt

import json
import sys

from datetime import datetime

# Was moved in SQLA 1.4
import sqlalchemy
if sqlalchemy.__version__.split(".") >= ["1", "4"]:
    from sqlalchemy.orm import DeclarativeMeta
else:
    from sqlalchemy.ext.declarative.api import DeclarativeMeta


class Users(DataModel, DB.Base, NotifyTable):
    class PropMap():
        def __init__(self, user):
            self.__user = user
            self.__struct = {}
            self.__dict = {}
            for prop in user._properties:
                if PropTypes.ismv(prop.tag):
                    if prop.tag in self.__struct:
                        self.__dict[self._name(prop.tag)].append(prop.val)
                        self.__struct[prop.tag].append(prop)
                    else:
                        self.__dict[self._name(prop.tag)] = [prop.val]
                        self.__struct[prop.tag] = [prop]
                else:
                    self.__dict[self._name(prop.tag)] = prop.val
                    self.__struct[prop.tag] = prop

        @staticmethod
        def _name(key):
            return key.lower() if isinstance(key, str) else PropTags.lookup(key, hex(key)).lower()

        def __contains__(self, o):
            return self._name(o) in self.__dict

        def __getitem__(self, k):
            return self.__dict[self._name(k)]

        def __len__(self):
            return len(self.__dict)

        def __repr__(self):
            return repr(self.__dict)

        def _add(self, prop):
            # Adding the property cascades its user into the session, so only add it when the user already is
            # there. A user still under construction would otherwise be autoflushed incomplete (no domain_id).
            # Users.create adds the user later, which then cascades to its properties.
            session = object_session(self.__user)
            if session is not None:
                session.add(prop)
            return prop

        def __setitem__(self, k, v):
            tag = PropTags.deriveTag(k)
            name = self._name(k)
            if not PropTypes.ismv(tag):
                if isinstance(v, (bytes, str)) and len(v) > 4000:
                    return  # Value is to long to be stored, omit to avoid corrupting store properties
                if tag in self.__struct:
                    if v is None:
                        self.__user._properties.remove(self.__struct.pop(tag))
                        self.__dict.pop(name, None)
                        return
                    self.__struct[tag].val = v
                elif v is None:
                    return
                else:
                    self.__struct[tag] = self._add(UserProperties(tag, v, self.__user))
                self.__dict[name] = self.__struct[tag].val
                return
            if v is None:
                v = []
            elif not isinstance(v, (list, tuple, set)):
                v = [v]
            values = self.__dict.get(name, ())
            current = self.__struct.get(tag, ())
            next = []
            for value in v:
                if v in current:
                    i = values.index(v)
                    values.pop(i)
                    next.append(current.pop(i))
                else:
                    next.append(self._add(UserProperties(tag, value, self.__user)))
            for rm in current:
                self.__user._properties.remove(rm)
            order = 1
            for up in next:
                up.orderID = order
                order += 1
            self.__dict[name] = v
            self.__struct[tag] = next

        def get(self, k, d=None):
            return self.__dict.get(self._name(k), d)

        def idmap(self):
            return {tag: [v.val for v in value] if PropTypes.ismv(tag) else value.val for tag, value in self.__struct.items()}

        def namemap(self):
            return self.__dict

        def items(self):
            return self.__dict.items()

        def update(self, data):
            for k, v in data.items():
                self[k] = v

        def rawmap(self):
            def getv(prop):
                return PropTypes.pyType(prop.baseType)(prop.content)
            return {tag: [getv(p) for p in prop] if PropTypes.ismv(tag) else getv(prop)
                    for tag, prop in self.__struct.items()}

    __tablename__ = "users"

    ID = Column("id", INTEGER(10, unsigned=True), nullable=False, primary_key=True, unique=True)
    username = Column("username", VARCHAR(320, charset="ascii"), nullable=False, unique=True)
    _password = Column("password", VARCHAR(40), nullable=False, server_default="")
    domainID = Column("domain_id", INTEGER(10, unsigned=True), nullable=False, index=True)
    maildir = Column("maildir", VARCHAR(128), nullable=False, server_default="")
    addressStatus = Column("address_status", TINYINT, nullable=False, server_default="0")
    privilegeBits = Column("privilege_bits", INTEGER(10, unsigned=True), nullable=False, default=0)
    externID = Column("externid", VARBINARY(64))
    ldapSyncState = OptionalC(135, "0", Column("ldap_sync_state", TINYINT, nullable=False, server_default="0"))
    chatID = OptionalC(78, "NULL", Column("chat_id", VARCHAR(26)))
    lang = Column("lang", VARCHAR(32), nullable=False, server_default="")
    homeserverID = OptionalC(104, "0", Column("homeserver", TINYINT(unsigned=True), nullable=False, server_default="0"))
    _syncPolicy = OptionalC(76, "NULL", Column("sync_policy", TEXT))
    _deprecated_maxSize = OptionalC(-111, "0", Column("max_size", INTEGER(10), nullable=False, default=0))
    _deprecated_addressType = OptionalC(-86, "NULL", Column("address_type", TINYINT, nullable=False, server_default="0"))
    _deprecated_subType = OptionalC(-85, "NULL", Column("sub_type", TINYINT, nullable=False, server_default="0"))
    _deprecated_groupID = Column("group_id", INTEGER(10, unsigned=True), nullable=False, index=True, default=0)

    domain = relationship("Domains", foreign_keys=domainID, primaryjoin="Users.domainID == Domains.ID")
    roles = relationship("AdminRoles", secondary="admin_user_role_relation", viewonly=True)
    _properties = relationship("UserProperties", cascade="all, delete-orphan", single_parent=True, passive_deletes=True,
                               order_by="UserProperties.orderID", back_populates="user")
    aliases = relationship("Aliases", cascade="all, delete-orphan", single_parent=True, passive_deletes=True,
                           back_populates="main")
    altnames = relationship("Altnames", cascade="all, delete-orphan", single_parent=True, passive_deletes=True,
                            back_populates="user")
    fetchmail = OptionalNC(75, [],
                           relationship("Fetchmail", cascade="all, delete-orphan", single_parent=True,
                                        order_by="Fetchmail.active.desc()", back_populates="user"))
    forward = relationship("Forwards", uselist=False, cascade="all, delete-orphan", back_populates="user",
                           passive_updates=False)
    homeserver = OptionalNC(104, None,
                            relationship("Servers", foreign_keys=homeserverID, primaryjoin="Users.homeserverID == Servers.ID"))
    mlist = relationship("MLists", back_populates="user", uselist=False)

    _dictmapping_ = ((Id(), Text("username", flags="patch")),
                     (Id("domainID", flags="init"),
                      {"attr": "ldapID", "flags": "patch"},
                      Int("ldapSyncState"),
                      Int("status", filter="set", flags="patch")),
                     (Text("lang", match=False, flags="patch"),
                      BoolP("pop3_imap", flags="patch"),
                      BoolP("smtp", flags="patch"),
                      BoolP("changePassword", flags="patch"),
                      BoolP("publicAddress", flags="patch"),
                      BoolP("privChat", flags="patch"),
                      BoolP("privVideo", flags="patch"),
                      BoolP("privFiles", flags="patch"),
                      BoolP("privArchive", flags="patch"),
                      BoolP("privWeb", flags="patch"),
                      BoolP("privEas", flags="patch"),
                      BoolP("privDav", flags="patch"),
                      RefProp("aliases", flags="patch, managed", link="aliasname", flat="aliasname", qopt=selectinload),
                      RefProp("altnames", flags="patch, managed", link="altname", qopt=selectinload),
                      RefProp("fetchmail", flags="managed, patch", link="ID", qopt=selectinload),
                      {"attr": "properties", "flags": "patch", "func": lambda p: p.namemap()},
                      RefProp("roles", qopt=selectinload),
                      RefProp("forward", flags="managed, patch"),
                      RefProp("mlist", filter="set", flat="ID"),
                      {"attr": "syncPolicy", "flags": "patch"},
                      {"attr": "chat", "flags": "patch"},
                      {"attr": "chatAdmin", "flags": "patch"},
                      Int("orgID"),
                      RefProp("homeserver", "homeserverID", flags="patch", filter="set", qopt=selectinload)),
                     ({"attr": "password", "flags": "init, hidden"},
                      Int("homeserverID", flags="hidden"),
                      Text("maildir", match=False, flags="hidden"),))

    USER_PRIVILEGE_POP3_IMAP = 1 << 0
    USER_PRIVILEGE_SMTP = 1 << 1
    USER_PRIVILEGE_CHGPASSWD = 1 << 2
    USER_PRIVILEGE_PUBADDR = 1 << 3
    USER_PRIVILEGE_CHAT = 1 << 4
    USER_PRIVILEGE_VIDEO = 1 << 5
    USER_PRIVILEGE_FILES = 1 << 6
    USER_PRIVILEGE_ARCHIVE = 1 << 7
    USER_PRIVILEGE_DETAIL1 = 1 << 8
    USER_PRIVILEGE_WEB = 1 << 9
    USER_PRIVILEGE_EAS = 1 << 10
    USER_PRIVILEGE_DAV = 1 << 11

    MAILUSER = 0x0
    DISTLIST = 0x1
    FORUM = 0x2
    AGENT = 0x3
    ORGANIZATION = 0x4
    PRIVATE_DISTLIST = 0x5
    REMOTE_MAILUSER = 0x6
    ROOM = 0x7
    EQUIPMENT = 0x8
    SEC_DISTLIST = 0x9
    CONTAINER = 0x100
    TEMPLATE = 0x101
    ADDRESS_TEMPLATE = 0x102
    SEARCH = 0x200

    NORMAL = 0
    SUSPENDED = 1
    ADMIN = 2
    DELETED = 3
    SHARED = 4
    CONTACT = 5
    USER_MASK = 0x07
    DOMAIN_MASK = 0x30

    SYNC_UNKNOWN = 0
    SYNC_SUCCESS = 1
    SYNC_FAILED = 2

    _chatUser = None
    _propcache = None

    @staticmethod
    def checkCreateParams(data, maildir=True):
        from orm.domains import Domains
        from tools.license import getLicense
        if "username" not in data:
            return "Missing username"
        # Chat login method stored with the user defaults, not a user attribute (read by GrochatService.createUser)
        data.pop("keycloak", None)
        if maildir and data.get("status", Users.NORMAL) == Users.NORMAL and Users.count() >= getLicense().users:
            return "License user limit exceeded"
        if "domainID" in data:
            domain = Domains.query.filter(Domains.ID == data.get("domainID")).first()
        elif "@" in data["username"]:
            domain = Domains.query.filter(Domains.domainname == data["username"].split("@")[1]).first()
        else:
            domain = None
        if domain is None:
            return "Invalid domain"
        if data.get("status") != Users.CONTACT:
            if "@" in data["username"]:
                dname = data["username"].split("@", 1)[1]
                if domain.domainname != dname and domain.displayname != dname:
                    return "Domain specifications do not match"
            else:
                data["username"] += "@"+domain.domainname
        data["domain"] = domain
        data["domainID"] = domain.ID
        if data.get("status") != Users.CONTACT:
            domainUsers = Users.count(Users.domainID == domain.ID)
            if domain.maxUser <= domainUsers:
                return "Maximum number of domain users reached"
        data["domainStatus"] = domain.domainStatus
        if "properties" not in data:
            data["properties"] = {}
        properties = data["properties"]
        properties["creationtime"] = datetime.now()
        if "displaytypeex" not in properties:
            properties["displaytypeex"] = 0

    def __init__(self, props, *args, **kwargs):
        self._permissions = None
        if props is None:
            return
        status = props.pop("domainStatus") << 4
        # Cache domainnames in the same organization to enforce valid aliases
        # Necessary because retrieving domainnames causes the partially created user to be flushed, resulting in DB errors
        self.orgDomains = {d._domainname for d in Domains.query.filter(Domains.orgID == props["domain"].orgID)
                                                               .with_entities(Domains._domainname)}
        # Set domain before applying props so the password setter can resolve the effective password policy
        self.domainID = props["domain"].ID
        self.fromdict(props, *args, **kwargs)
        self.addressStatus = (self.addressStatus or 0) | status

    def fromdict(self, patches, syncStore=True, *args, **kwargs):
        from orm.domains import Domains
        from tools.license import getLicense
        domain = patches.pop("domain", None) or Domains.query.filter(Domains.ID == self.domainID).first()

        isContact = patches.get("status", self.status) == Users.CONTACT
        if self.status != Users.NORMAL and patches.get("status", None) == Users.NORMAL:
            if Users.count() >= getLicense().users:
                raise ValueError("License user limit exceeded")
            if Users.count(Users.domainID == domain.ID) >= domain.maxUser:
                raise ValueError("Maximum number of domain users reached")

        renamed = "username" in patches and patches["username"] != self.username
        if renamed:
            username = patches.pop("username")
            if "@" in username:
                uname, dname = username.split("@", 1)
                if dname != domain.domainname and dname != domain.displayname:
                    raise ValueError("Domain specifications mismatch.")
                self.username = uname+"@"+domain.domainname
            elif not isContact:
                self.username = username+"@"+domain.domainname
            elif self.username is None:
                self.username = username
            else:
                raise ValueError("'{}' is not a valid e-mail address".format(username))
            if not isContact and not formats.email.match(username):
                raise ValueError("'{}' is not a valid e-mail address".format(username))

        # Cleanup incorrectly saved aliases in DB
        currentAliases = self.aliases
        if len([a for a in currentAliases if any(char.isupper() for char in a.aliasname)]) > 0:
            DataModel.fromdict(self, { "aliases": [] })
            DB.session.flush()
            DataModel.fromdict(self, { "aliases": set([a.aliasname.lower() for a in currentAliases])})
            DB.session.flush()

        # Deduplicate aliases and remove aliases that equals username
        if "aliases" in patches:
            aliases = set([alias.lower() for alias in patches.get("aliases") if alias.lower() != self.username])
            patches["aliases"] = aliases

        # Deduplicate altnames and remove altnames that equals username
        if "altnames" in patches:
            altnames = set([alt["altname"].lower() for alt in patches.get("altnames") if alt["altname"].lower() != self.username])
            altnames = [{
                "altname": altname,
            } for altname in altnames]
            patches["altnames"] = altnames

        DataModel.fromdict(self, patches, *args, **kwargs)
        # The MTA looks up forwards by username, which therefore must be the address of a real user
        if (renamed or "forward" in patches or "status" in patches) and self.forward is not None and \
           (self.status == Users.CONTACT or self.username.find("@") < 1):
            raise ValueError("E-mail forwards require a user with a mail address")

        # Check if forward target is within the admin's permission scope
        if "forward" in patches and patches["forward"] is not None and patches["forward"]["destination"] is not None:
            usersInPScope = usersInPermissionScope(allowShared=True)
            if patches["forward"]["destination"].lower() not in [user.username.lower() for user in usersInPScope]:
                from api.errors import InsufficientPermissions
                raise InsufficientPermissions("Cannot forward e-mail to mailbox outside of permission scope")

        displaytype = self.properties.get("displaytypeex", 0)
        if displaytype in (0, 1, 7, 8):
            self._deprecated_addressType, self._deprecated_subType = self._decodeDisplayType(displaytype)
        if self.chatID:
            with Service("chat", errors=Service.SUPPRESS_INOP) as chat:
                self._chatUser = chat.updateUser(self, False)
        if syncStore == "always" or (syncStore and "properties" in patches):
            delete = [PropTags.deriveTag(tag) for tag, val in patches["properties"].items() if val is None] \
                if "properties" in patches else None
            self.syncStore(delete=delete)

    def todict(self, spec, *args, **kwargs):
        data = DataModel.todict(self, spec, *args, **kwargs)
        if isinstance(spec, int) and spec >= 2:
            self.embedStoreProperties()
        return data

    @staticmethod
    def _decodeDisplayType(displaytype):
        if displaytype == 0:
            return 0, 0
        elif displaytype == 1:
            return 2, 0
        elif displaytype == 7:
            return 0, 1
        elif displaytype == 8:
            return 0, 2
        raise ValueError("Unknown display type "+str(displaytype))

    def baseName(self):
        return self.username.rsplit("@", 1)[0]

    def domainName(self):
        return self.username.rsplit("@", 1)[1] if "@" in self.username else None

    def permissions(self):
        if self.ID == 0:
            from tools.permissions import Permissions
            return Permissions.sysadmin()
        if not hasattr(self, "_permissions") or self._permissions is None:
            from .roles import AdminUserRoleRelation as AURR, AdminRolePermissionRelation as ARPR, AdminRoles as AR
            from tools.permissions import Permissions
            perms = ARPR.query.filter(AURR.userID == self.ID).join(AR).join(AURR).all()
            self._permissions = Permissions.fromDB(perms)
        return self._permissions

    def getProp(self, name):
        return self.properties[name].val if name in self.properties else None

    @property
    def password(self):
        return self._password

    @password.setter
    def password(self, pw):
        if DB.minVersion(109):
            from orm.domains import OrgParam
            with DB.session.no_autoflush:
                orgID = Domains.query.filter(Domains.ID == self.domainID).with_entities(Domains.orgID).scalar()
                policy = OrgParam.effectivePasswordPolicy(orgID)
            if len(pw) < policy["pc_minLength"]:
                raise ValueError("Password must be at least {} characters long".format(policy["pc_minLength"]))
            if policy["pc_requireUppercase"] and not any(c.isupper() for c in pw):
                raise ValueError("Password must contain at least one uppercase letter")
            if policy["pc_requireLowercase"] and not any(c.islower() for c in pw):
                raise ValueError("Password must contain at least one lowercase letter")
            if policy["pc_requireNumbers"] and not any(c.isdigit() for c in pw):
                raise ValueError("Password must contain at least one number")
            if policy["pc_requireSpecialChars"] and all(c.isalnum() for c in pw):
                raise ValueError("Password must contain at least one special character")
        # On OpenBSD only blowfish is supported
        if sys.platform.startswith("openbsd"):
            self._password = bcrypt.hash(pw)
        else:
            self._password = sha512_crypt.hash(pw)

    def chkPw(self, pw):
        try:
            if self.password.startswith(("$2a$", "$2b$", "$2y$")):
                return bcrypt.verify(pw, self.password)
            return sha512_crypt.verify(pw, self.password)
        except ValueError:
            return False

    @property
    def propmap_id(self):
        if self._propcache is None:
            self._propcache = self.PropMap(self)
        return self._propcache.idmap()

    @property
    def properties(self):
        if self._propcache is None:
            self._propcache = self.PropMap(self)
        return self._propcache

    @properties.setter
    def properties(self, values):
        if self._propcache is None:
            self._propcache = self.PropMap(self)
        self._propcache.update(values)

    @property
    def syncPolicy(self):
        try:
            return json.loads(self._syncPolicy)
        except Exception:
            return None

    @syncPolicy.setter
    def syncPolicy(self, value):
        self._syncPolicy = json.dumps(value, separators=(",", ":")) if value is not None else None

    def _setPB(self, bit, val):
        self.privilegeBits = (self.privilegeBits or 0) | bit if val else (self.privilegeBits or 0) & ~bit

    def _getPB(self, bit):
        return self.privilegeBits if isinstance(self, DeclarativeMeta) else bool((self.privilegeBits or 0) & bit)

    @hybrid_property
    def pop3_imap(self):
        return self._getPB(self.USER_PRIVILEGE_POP3_IMAP)

    @pop3_imap.setter
    def pop3_imap(self, val):
        self._setPB(self.USER_PRIVILEGE_POP3_IMAP, val)

    @pop3_imap.expression
    def pop3_imap(cls):
        return cls.privilegeBits.op("&")(cls.USER_PRIVILEGE_POP3_IMAP) != 0

    @hybrid_property
    def smtp(self):
        return self._getPB(self.USER_PRIVILEGE_SMTP)

    @smtp.setter
    def smtp(self, val):
        self._setPB(self.USER_PRIVILEGE_SMTP, val)

    @smtp.expression
    def smtp(cls):
        return cls.privilegeBits.op("&")(cls.USER_PRIVILEGE_SMTP) != 0

    @hybrid_property
    def changePassword(self):
        return self._getPB(self.USER_PRIVILEGE_CHGPASSWD)

    @changePassword.setter
    def changePassword(self, val):
        self._setPB(self.USER_PRIVILEGE_CHGPASSWD, val)

    @changePassword.expression
    def changePassword(cls):
        return cls.privilegeBits.op("&")(cls.USER_PRIVILEGE_CHGPASSWD) != 0

    @hybrid_property
    def publicAddress(self):
        return self._getPB(self.USER_PRIVILEGE_PUBADDR)

    @publicAddress.setter
    def publicAddress(self, val):
        self._setPB(self.USER_PRIVILEGE_PUBADDR, val)

    @publicAddress.expression
    def publicAddress(cls):
        return cls.privilegeBits.op("&")(cls.USER_PRIVILEGE_PUBADDR) != 0

    @hybrid_property
    def privChat(self):
        return self._getPB(self.USER_PRIVILEGE_CHAT)

    @privChat.setter
    def privChat(self, val):
        self._setPB(self.USER_PRIVILEGE_CHAT, val)

    @privChat.expression
    def privChat(cls):
        return cls.privilegeBits.op("&")(cls.USER_PRIVILEGE_CHAT) != 0

    @hybrid_property
    def privVideo(self):
        return self._getPB(self.USER_PRIVILEGE_VIDEO)

    @privVideo.setter
    def privVideo(self, val):
        self._setPB(self.USER_PRIVILEGE_VIDEO, val)

    @privVideo.expression
    def privVideo(cls):
        return cls.privilegeBits.op("&")(cls.USER_PRIVILEGE_VIDEO) != 0

    @hybrid_property
    def privFiles(self):
        return self._getPB(self.USER_PRIVILEGE_FILES)

    @privFiles.setter
    def privFiles(self, val):
        self._setPB(self.USER_PRIVILEGE_FILES, val)

    @privFiles.expression
    def privFiles(cls):
        return cls.privilegeBits.op("&")(cls.USER_PRIVILEGE_FILES) != 0

    @hybrid_property
    def privArchive(self):
        return self._getPB(self.USER_PRIVILEGE_ARCHIVE)

    @privArchive.setter
    def privArchive(self, val):
        self._setPB(self.USER_PRIVILEGE_ARCHIVE, val)

    @privArchive.expression
    def privArchive(cls):
        return cls.privilegeBits.op("&")(cls.USER_PRIVILEGE_ARCHIVE) != 0

    @hybrid_property
    def privWeb(self):
        return self._getPB(self.USER_PRIVILEGE_WEB) or not self._getPB(self.USER_PRIVILEGE_DETAIL1)

    @privWeb.setter
    def privWeb(self, val):
        self._setPB(self.USER_PRIVILEGE_WEB, val)
        self._setPB(self.USER_PRIVILEGE_DETAIL1, True)

    @privWeb.expression
    def privWeb(cls):
        return cls.privilegeBits.op("&")(cls.USER_PRIVILEGE_WEB | cls.USER_PRIVILEGE_DETAIL1) != cls.USER_PRIVILEGE_DETAIL1

    @hybrid_property
    def privEas(self):
        return self._getPB(self.USER_PRIVILEGE_EAS) or not self._getPB(self.USER_PRIVILEGE_DETAIL1)

    @privEas.setter
    def privEas(self, val):
        self._setPB(self.USER_PRIVILEGE_EAS, val)
        self._setPB(self.USER_PRIVILEGE_DETAIL1, True)

    @privEas.expression
    def privEas(cls):
        return cls.privilegeBits.op("&")(cls.USER_PRIVILEGE_EAS | cls.USER_PRIVILEGE_DETAIL1) != cls.USER_PRIVILEGE_DETAIL1

    @hybrid_property
    def privDav(self):
        return self._getPB(self.USER_PRIVILEGE_DAV) or not self._getPB(self.USER_PRIVILEGE_DETAIL1)

    @privDav.setter
    def privDav(self, val):
        self._setPB(self.USER_PRIVILEGE_DAV, val)
        self._setPB(self.USER_PRIVILEGE_DETAIL1, True)

    @privDav.expression
    def privDav(cls):
        return cls.privilegeBits.op("&")(cls.USER_PRIVILEGE_DAV | cls.USER_PRIVILEGE_DETAIL1) != cls.USER_PRIVILEGE_DETAIL1

    @property
    def ldapID(self):
        from services.ldap import LdapService
        return None if self.externID is None else LdapService.escape_filter_chars(self.externID)

    @ldapID.setter
    def ldapID(self, value):
        from services.ldap import LdapService
        self.externID = None if value is None else LdapService.unescapeFilterChars(value)

    @hybrid_property
    def status(self):
        return (self.addressStatus or 0) & self.USER_MASK

    @status.setter
    def status(self, val):
        from tools.license import getLicense
        if self.status and not val and Users.count() >= getLicense().users:
            raise ValueError("License user limit exceeded")
        restored = []
        if self.status in [self.DELETED ,self.ADMIN] and val not in [self.DELETED ,self.ADMIN] and self.ID is not None:
            from tools.storage import requireStore
            from tools.tasq import TasQServer
            Users.query.filter(Users.ID == self.ID).with_for_update().first()  # Same lock order as deletion tasks
            requireStore(self)  # A deletion may have removed the store
            restored = TasQServer.cancelUserDeletion(self.ID, "User was restored")
        self.addressStatus = ((self.addressStatus or 0) & ~self.USER_MASK) | (val & self.USER_MASK)
        if any(params.get("chatActive") for params in restored) and not self.addressStatus:
            with Service("chat", errors=Service.SUPPRESS_ALL) as chat:
                chat.activateUser(self, True)

    @status.expression
    def status(cls):
        return cls.addressStatus.op("&")(cls.USER_MASK)

    @hybrid_property
    def domainStatus(self):
        return (self.addressStatus & self.DOMAIN_MASK) >> 4

    @domainStatus.setter
    def domainStatus(self, val):
        self.addressStatus = (self.addressStatus & ~self.DOMAIN_MASK) | (val << 4 & self.DOMAIN_MASK)

    @domainStatus.expression
    def domainStatus(cls):
        return cls.addressStatus.op("&")(cls.DOMAIN_MASK).op(">>")(4)

    @property
    def chat(self):
        """Whether the chat user is active, or None if grommunio-chat is not reachable."""
        if not self.chatID:
            return False
        if self._chatUser is None:
            chatUser = Service.Unknown
            with Service("chat", errors=Service.SUPPRESS_INOP) as chat:
                chatUser = chat.getUser(self.chatID)
            if chatUser is Service.Unknown:
                return None
            self._chatUser = chatUser
        if not self._chatUser:
            return False
        domainChat = self.domain.chat
        return None if domainChat is None else domainChat and self._chatUser["delete_at"] == 0

    @chat.setter
    def chat(self, value):
        if value is None or value == self.chat:
            return
        if not DB.minVersion(78):
            raise ValueError("Cannot activate chat - please upgrade database schema to at least 78")
        if value and self.addressStatus:
            raise ValueError("Cannot activate chat for locked user")
        err_prefix = "Could not enable chat for user '{}': ".format(self.username)
        if self.domain.chat is False:
            logger.warning(err_prefix+"chat is not enabled for domain")
            return
        with Service("chat") as chat:
            if isinstance(value, str):
                tmp = chat.getUser(value)
                if tmp is None:
                    logger.warning(err_prefix+"chat user not found")
                    return
                self.chatID = value
                self._chatUser = tmp
                return
            if self._chatUser:
                tmp = chat.activateUser(self, value)
                if tmp:
                    self._chatUser["delete_at"] = not value
                err = "Failed to "+("" if value else "de")+"activate chat user"
            else:
                tmp = chat.createUser(self)
                if tmp:
                    self._chatUser = tmp
                err = err_prefix+"Failed to create user"
            if tmp is None:
                logger.warning(err)

    @property
    def chatAdmin(self):
        return self.chat and "system_admin" in self._chatUser["roles"].split(" ")

    @chatAdmin.setter
    def chatAdmin(self, value):
        if value is None or not self.chat or self.chatAdmin == bool(value):
            return
        if value:
            tmpRoles = " ".join(self._chatUser["roles"].split(" ")+["system_admin"])
        else:
            tmpRoles = " ".join(role for role in self._chatUser["roles"].split(" ") if role != "system_admin")
        with Service("chat") as chat:
            tmp = chat.setUserRoles(self.chatID, tmpRoles)
        if tmp is None:
            logger.warning("Failed to update chat user")
        self._chatUser["roles"] = tmpRoles

    @validates("aliases")
    def checkAlias(self, key, value, *args):
        # Disable autoflush: during user creation the partially initialized user
        # may already be pending and would be flushed without domainID set
        with DB.session.no_autoflush:
            domains = getattr(self, "orgDomains", None) or\
                        [d._domainname for d in Domains.query.with_entities(Domains._domainname).filter(Domains.orgID == self.orgID)]
            domains = [domain.lower() for domain in domains]
            alias = value.aliasname.lower()
            splits = alias.split("@")
            if not (len(splits) > 1 and alias.split("@")[1] in domains):
                raise ValueError(f"Cannot use alias from foreign domain: {alias}")
            if Users.query.filter(func.lower(Users.username) == alias, Users.ID != self.ID).first() is not None:
                raise ValueError("'{}' already exists as a user".format(alias))

            # Alias mustn't be existing alias of other user
            aliases = [a.aliasname for a in Aliases.query.with_entities(Aliases.aliasname).filter(Aliases.mainname != self.username)]
            if alias in aliases:
                raise ValueError(f"Alias '{alias}' already belongs '{Aliases.query.filter(Aliases.aliasname == alias).first().mainname}'")

            # Alias mustn't be existing username/email
            usernames = [user.username.lower() for user in Users.query.with_entities(Users.username)]
            if alias in usernames:
                raise ValueError(f"Altname '{alias}' is already defined as an email address")

        return value

    @validates("altnames")
    def checkAltname(self, key, value, *args):
        # Disable autoflush: during user creation the partially initialized user
        # may already be pending and would be flushed without domainID set
        if value is None or value.altname is None:
            return value
        with DB.session.no_autoflush:
            altname = value.altname.lower()

            # Altname mustn't be existing altname
            altnames = [alt.altname.lower() for alt in Altnames.query.with_entities(Altnames.altname).filter(Altnames.userID != self.ID)]
            if altname in altnames:
                raise ValueError(f"Altname '{altname}' already belongs to '{Altnames.query.filter(Altnames.altname == altname).first().user.username}'")

            # Altname mustn't be existing username/email
            usernames = [user.username.lower() for user in Users.query.with_entities(Users.username)]
            if altname in usernames:
                raise ValueError(f"Altname '{altname}' is already defined as an email address")

        return value

    @validates("_syncPolicy")
    def triggerSyncPolicyUpdate(self, key, value, *args):
        if value != self._syncPolicy:
            with Service("redis", errors=Service.SUPPRESS_INOP) as r:
                r.delete("grommunio-sync:policycache-"+self.username)
        return value

    @validates("homeserverID")
    def checkHomeserver(self, key, value, *args):
        from tools.config import Config
        if self.homeserverID and value != self.homeserverID and Config["options"].get("serverExplicitMount"):
            raise ValueError("Cannot change homeserver with explicitly mounted home-directories")
        from .misc import Servers
        if value and Servers.query.filter(Servers.ID == value).count() == 0:
            raise ValueError("Invalid homeserver")
        return value or 0

    @staticmethod
    def count(*filters):
        """Count users.

        Applies filters to only count real users (DISPLAYTYPEEX == 0) and ignore the admin user (ID == 0).

        Parameters
        ----------
        filters : iterable, optional
            Additional filter expressions to use. The default is ().

        Returns
        -------
        int
            Number of users
        """
        return Users.query.with_entities(Users.ID)\
                          .filter(Users.ID != 0, Users.maildir != "", Users.status == Users.NORMAL, *filters)\
                          .count()

    def delete(self, deleteChatUser=True):
        """Delete user from database.

        Also cleans up entries in forwards and associations tables.

        Parameters
        ----------
        filters : iterable, optional
            Additional filter expressions to use. The default is ().

        Returns
        -------
        str
            Error message or None if successful.
        """
        from .mlists import Associations, MLists
        if self.ID == 0:
            raise ValueError("Cannot delete superuser")
        Forwards.query.filter(Forwards.username == self.username).delete(synchronize_session=False)
        Associations.query.filter(Associations.username == self.username).delete(synchronize_session=False)
        MLists.query.filter(MLists.listname == self.username).delete(synchronize_session=False)
        if self.chatID is not None:
            from services import Service
            with Service("chat", errors=Service.SUPPRESS_ALL) as chat:
                chat.deleteUser(self) if deleteChatUser else chat.activateUser(self, False)
        DB.session.delete(self)

    @staticmethod
    def create(props, externID=None, sync=True, maildir=True, *args, **kwargs):
        from .misc import Servers
        from tools.misc import AutoClean
        from tools.storage import UserSetup
        error = Users.checkCreateParams(props, maildir)
        chat = props.pop("chat", None)
        if error is not None:
            return error, 400
        try:
            user = Users(props)
            user.externID = externID
            if externID is not None:
                user.ldapSyncState = Users.SYNC_SUCCESS
        except (InvalidAttributeError, MismatchROError, MissingRequiredAttributeError, ValueError) as err:
            return err.args[0], 400
        displaytype = user.properties.get("displaytypeex", 0)
        if maildir and displaytype not in (Users.MAILUSER, Users.ROOM, Users.EQUIPMENT):  # Refused by the mailbox servers
            return "No mailbox can be created for display type {}".format(displaytype), 400
        try:
            with AutoClean(lambda: DB.session.rollback()):
                DB.session.add(user)
                DB.session.flush()
                if maildir:
                    user.homeserverID, prefix = Servers.allocUser(user.ID, props.get("homeserver"))
                    # Not usable while its directory may still be that of an earlier user
                    status, user.addressStatus = user.addressStatus, user.addressStatus & ~Users.USER_MASK | Users.DELETED
                    us = UserSetup(user, DB.session, prefix)
                    us.run()
                    if not us.success:
                        DB.session.rollback()
                        if inspect(user).persistent:  # Was committed for the mailbox server
                            DB.session.delete(user)
                            DB.session.commit()
                        return "Error during user setup: "+us.error, us.errorCode
                    DB.session.commit()  # The status is written without reading the row again
                    user.addressStatus = status
                    Users.NTtouch()  # Reload the services again now that the user is visible
                    DB.session.commit()
                if chat:
                    try:
                        user.chat = chat
                    except ValueError as err:
                        logger.error("Failed to activate chat: "+err.args[0])
                DB.session.commit()
                if sync:
                    try:
                        user.syncStore()
                    except Exception:
                        pass
                    return user, 201
        except IntegrityError as err:
            return "Object violates database constraints "+err.orig.args[1], 400
        except Exception as err:
            DB.session.rollback()
            return "Failed to create user "+" - ".join(str(arg) for arg in err.args), 500

    @classmethod
    def mkContact(cls, props, externID=None, *args, **kwargs):
        smtpaddress = props.get("username")
        props["status"] = Users.CONTACT
        props["username"] = "temp"
        error = Users.checkCreateParams(props)
        if smtpaddress:
            props["properties"][PropTags.SMTPADDRESS] = smtpaddress
        props["properties"][PropTags.DISPLAYTYPEEX] = Users.REMOTE_MAILUSER
        if error is not None:
            return error, 400
        try:
            user = Users(props)
            user.externID = externID
        except (InvalidAttributeError, MismatchROError, MissingRequiredAttributeError, ValueError) as err:
            return err.args[0], 400
        try:
            DB.session.add(user)
            DB.session.flush()
            user.username = "contact-"+str(user.ID)
            DB.session.commit()
            return user, 201
        except IntegrityError as err:
            return "Object violates database constraints "+err.orig.args[1], 400
        except Exception as err:
            DB.session.rollback()
            return "Failed to create contact"+" - ".join(str(arg) for arg in err.args), 500

    @classmethod
    def _commit(*args, **kwargs):
        with Service("systemd", errors=Service.SUPPRESS_ALL) as sysd:
            sysd.reloadService("gromox-http.service", "gromox-zcore.service")

    @validates("username")
    def validateUsername(self, key, value, *args):
        if self.username == value:
            return value
        # Check if username already exists
        if value in [user.username for user in Users.query.with_entities(Users.username).filter(Users.ID != self.ID)]:
            raise ValueError("Username is already taken")
        if Altnames.query.filter(Altnames.altname == value, Altnames.userID != (self.ID)).count():
            raise ValueError(f"Username is already used as altname of '{Altnames.query.filter(Altnames.altname == value).first().user.username}'")
        if Aliases.query.filter(Aliases.aliasname == value, Aliases.mainname != (self.username or "")).count():
            raise ValueError(f"Username is already used as an alias of '{Aliases.query.filter(Aliases.aliasname == value).first().mainname}'")
        return value

    def syncStore(self, delete=None):
        """Write all properties to the exmdb store.

        For users without a store, this function has no effect.

        Parameters
        ----------
        delete : List[int], optional
            List of tags to delete. The default is None.
        """
        if not self.maildir:
            return
        with Service("exmdb") as exmdb:
            props = []
            for tag, value in self.properties.rawmap().items():
                if PropTags.isNamed(tag):
                    continue
                try:
                    props.append(exmdb.TaggedPropval(tag, value))
                except Exception:
                    pass
            client = exmdb.user(self)
            client.setStoreProperties(0, props)
            if delete:
                client.removeStoreProperties(delete)

    def embedStoreProperties(self):
        """Retrieve store properties and embed them in MySQL properties.

        If the user has no store, the call has no effect.
        """
        if not self.maildir:
            return
        with Service("exmdb", errors=Service.SUPPRESS_ALL) as exmdb:
            client = exmdb.user(self)
            tags = client.getAllStoreProperties()
            tags = [t for t in tags
                    if t & 0xFFFF not in (PropTypes.BINARY, PropTypes.BINARY_ARRAY) and not PropTags.isNamed(t)]
            props = client.getStoreProperties(0, tags)
            self.properties.update({prop.tag: prop.val for prop in props})
            DB.session.commit()


class UserProperties(DB.Base):
    __tablename__ = "user_properties"

    supportedTypes = PropTypes.intTypes | PropTypes.floatTypes | {PropTypes.STRING, PropTypes.WSTRING}

    userID = Column("user_id", INTEGER(unsigned=True), ForeignKey(Users.ID, ondelete="cascade", onupdate="cascade"), primary_key=True)
    tag = Column("proptag", INTEGER(unsigned=True), primary_key=True)
    orderID = Column("order_id", INTEGER(unsigned=True), primary_key=True, server_default="1")
    _propvalbin = Column("propval_bin", VARBINARY(4096))
    _propvalstr = Column("propval_str", VARCHAR(4096))

    user = relationship(Users, back_populates="_properties")

    def __init__(self, tag, value, user):
        if tag & 0x0FFF not in self.supportedTypes:
            raise NotImplementedError("Prop type is currently not supported")
        self.tag = tag
        self.val = value
        self.user = user

    @property
    def name(self):
        if self.tag is None:
            return None
        tagname = PropTags.lookup(self.tag, None)
        return tagname.lower() if tagname else "<unknown>"

    @name.setter
    def name(self, value):
        tag = getattr(PropTags, value.upper(), None)
        if tag is None:
            raise ValueError("Unknown PropTag '{}'".format(value))
        if tag & 0x0FFF not in self.supportedTypes:
            raise ValueError("{}: Tag type {} is not supported".format(PropTags.lookup(tag), PropTypes.lookup(tag)))
        self.tag = tag

    @property
    def type(self):
        return self.tag & 0xFFFF

    @property
    def baseType(self):
        return self.tag & 0x0FFF

    @property
    def val(self):
        if self.type == PropTypes.BINARY:
            return self._propvalbin
        if self.type == PropTypes.FILETIME:
            return datetime.fromtimestamp(nxTime(int(self._propvalstr))).strftime("%Y-%m-%d %H:%M:%S")
        return PropTypes.pyType(self.type)(self._propvalstr)

    @val.setter
    def val(self, value):
        value = PropTags.convertValue(self.tag, value)
        if self.type == PropTypes.BINARY:
            self._propvalbin = value
        else:
            self._propvalstr = str(value)

    @property
    def content(self):
        return self._propvalbin if self.baseType == PropTypes.BINARY else self._propvalstr


class Aliases(DataModel, DB.Base, NotifyTable):
    __tablename__ = "aliases"

    aliasname = Column("aliasname", VARCHAR(128), nullable=False, unique=True, primary_key=True)
    mainname = Column("mainname", VARCHAR(128), ForeignKey(Users.username, ondelete="cascade", onupdate="cascade"),
                      nullable=False, index=True)

    main = relationship(Users, back_populates="aliases")

    _dictmapping_ = ((Text("aliasname", flags="init"),),
                     (Text("mainname", flags="init"),))


    def __str__(self):
        return "{} -> {}".format(self.mainname, self.aliasname)


    def __init__(self, aliasname, main, *args, **kwargs):
        if main.ID == 0:
            raise ValueError("Cannot alias superuser")
        self.aliasname = aliasname.lower()
        self.main = main
        self.fromdict(aliasname)

    def fromdict(self, aliasname, *args, **kwargs):
        if not formats.email.match(aliasname):
            raise ValueError("'{}' is not a valid email address".format(aliasname))
        self.aliasname = aliasname.lower()
        return self

    @classmethod
    def _commit(*args, **kwargs):
        with Service("systemd", errors=Service.SUPPRESS_ALL) as sysd:
            sysd.reloadService("gromox-delivery.service", "gromox-http.service", "gromox-zcore.service")


class Altnames(DataModel, DB.Base):
    __tablename__ = "altnames"

    userID = Column("user_id", INTEGER(unsigned=True), ForeignKey(Users.ID, ondelete="cascade", onupdate="cascade"), primary_key=True)
    altname = Column("altname", VARCHAR(320), primary_key=True)
    magic = Column("magic", INTEGER(unsigned=True), server_default="0")

    user = relationship(Users, back_populates="altnames")

    def __init__(self, data, user, *args, **kwargs):
        self.user = user
        self.fromdict(data)

    _dictmapping_ = ((Text("altname", flags="patch"), Int("magic"),),)

    def __str__(self):
        return "{}".format(self.altname)


class Fetchmail(DataModel, DB.Base):
    __tablename__ = "fetchmail"

    _sa = ("password", "kerberos_v5", "kerberos", "kerberos_v4", "gssapi", "cram-md5", "otp", "ntlm", "msn", "ssh", "any")

    ID = Column("id", INTEGER(10, unsigned=True), nullable=False, primary_key=True)
    userID = Column("user_id", INTEGER(10, unsigned=True), ForeignKey(Users.ID), nullable=False)
    mailbox = Column("mailbox", VARCHAR(255), nullable=False)
    active = Column("active", TINYINT(1, unsigned=True), nullable=False, server_default="1")
    srcServer = Column("src_server", VARCHAR(255), nullable=False)
    srcAuth = Column("src_auth", ENUM(*_sa), nullable=False, server_default="password")
    srcUser = Column("src_user", VARCHAR(255), nullable=False)
    srcPassword = Column("src_password", VARCHAR(255), nullable=False)
    srcFolder = Column("src_folder", VARCHAR(255), nullable=False, default="")
    fetchall = Column("fetchall", TINYINT(1, unsigned=True), nullable=False, server_default="0")
    keep = Column("keep", TINYINT(1, unsigned=True), nullable=False, server_default="1")
    protocol = Column("protocol", ENUM("POP3", "IMAP", "POP2", "ETRN", "AUTO"), nullable=False, server_default='IMAP')
    useSSL = Column("usessl", TINYINT(1, unsigned=True), nullable=False, server_default="1")
    sslCertCheck = Column("sslcertck", TINYINT(1, unsigned=True), nullable=False, server_default="0")
    sslCertPath = Column("sslcertpath", VARCHAR(255, charset="utf8"))
    sslFingerprint = Column("sslfingerprint", VARCHAR(255, charset="latin1"))
    extraOptions = Column("extra_options", TEXT)
    date = Column("date", TIMESTAMP, nullable=False, server_default="current_timestamp()", onupdate=func.current_timestamp())

    user = relationship(Users)

    _dictmapping_ = ((Id(), Text("mailbox", flags="patch"),
                      Bool("active", flags="patch"),
                      Text("srcServer", flags="patch"),
                      Text("srcUser", flags="patch"),
                      Date("date", time=True),
                      Text("srcAuth", flags="patch"),
                      Text("srcPassword", flags="patch"),
                      Text("srcFolder", flags="patch"),
                      Bool("fetchall", flags="patch"),
                      Bool("keep", flags="patch"),
                      Text("protocol", flags="patch"),
                      Bool("useSSL", flags="patch"),
                      Bool("sslCertCheck", flags="patch"),
                      Text("sslCertPath", flags="patch"),
                      Text("sslFingerprint", flags="patch"),
                      Text("extraOptions", flags="patch")),
                     (Id("userID", flags="hidden"),))

    def __init__(self, props, user, *args, **kwargs):
        self.user = user
        if "mailbox" not in props:
            self.mailbox = user.username
        self.fromdict(props)

    @validates("mailbox")
    def validateMailbox(self, key, value, *args):
        if not formats.email.match(value):
            raise ValueError("'{}' is not a valid e-mail address".format(value))
        return value

    @validates("srcPassword")
    def validatePassword(self, key, value, *args):
        return value.replace("'", "").replace('"', '')

    @validates("srcServer")
    def validateServer(self, key, value, *args):
        if not formats.domain.match(value.split(":", 1)[0]):
            raise ValueError("'{}' is not a valid domain".format(value))
        return value

    def __str__(self):
        fetchoptions = "options"
        if self.useSSL == 1:
            fetchoptions += " ssl"
            if self.sslFingerprint:
                fetchoptions = " sslfingerprint '{}'".format(self.sslFingerprint)
            if self.sslCertCheck == 1:
                fetchoptions += " sslcertck"
            if self.sslCertPath:
                fetchoptions += "sslcertpath "+self.sslCertPath
        fetchoptions += " nofetchall" if self.fetchall == 0 else " fetchall"
        fetchoptions += " keep" if self.keep == 1 else " nokeep"
        if self.extraOptions:
            fetchoptions += " "+self.extraOptions
        server, service = self.srcServer.split(":", 1) if ":" in self.srcServer else (self.srcServer, None)
        service = " service "+service if service else ""
        srcFolder = " folder "+self.srcFolder if self.srcFolder and self.protocol not in ("POP3", "ETRN", "ODMR") else ""
        return "poll {} with proto {}{} user {} there with password '{}' is {} here{} {}\n"\
            .format(server, self.protocol, service, self.srcUser, self.srcPassword, self.mailbox, srcFolder, fetchoptions)


# Available as of n93
class UserDevices(DataModel, DB.Base):
    __tablename__ = "user_devices"

    ID = Column("id", INTEGER(unsigned=True), primary_key=True)
    userID = Column("user_id", INTEGER(unsigned=True), ForeignKey(Users.ID), nullable=False)
    deviceID = Column("device_id", VARCHAR(64), nullable=False)
    status = Column("status", INTEGER(unsigned=True), nullable=False, server_default="0")

    STATUS_NA = 0
    STATUS_OK = 1 << 0
    STATUS_PENDING = 1 << 1
    STATUS_REQUESTED = 1 << 2
    STATUS_WIPED = 1 << 3

    DEFAULT = {"status": STATUS_NA}

    _dictmapping_ = ((Id(), Id("userID", flags="init"), Id("deviceID", flags="init"), Int("status", flags="patch")),)


class UserDeviceHistory(DataModel, DB.Base):
    __tablename__ = "user_device_history"

    ID = Column("id", INTEGER(unsigned=True), primary_key=True)
    userDeviceID = Column("user_device_id", INTEGER(unsigned=True), ForeignKey(UserDevices.ID), nullable=False)
    time = Column("time", TIMESTAMP, nullable=False, server_default="now()")
    remoteIP = Column("remote_ip", VARCHAR(64), nullable=True)
    status = Column("status", INTEGER(unsigned=True), nullable=False, server_default="0")

    _dictmapping_ = ((Id(), Id("userDeviceID", flags="init")),
                     (DataModel.Prop("time", func=lambda date: int(date.timestamp()) if date else None, flags="init,sort"),
                      Text("remoteIP", flags="init"),
                      Int("status", flags="init")))


class UserSecondaryStores(DB.Base):
    __tablename__ = "secondary_store_hints"

    primaryID = Column("primary", INTEGER(unsigned=True), ForeignKey(Users.ID), primary_key=True)
    secondaryID = Column("secondary", INTEGER(unsigned=True), ForeignKey(Users.ID), primary_key=True)


class Forwards(DataModel, DB.Base):
    __tablename__ = "forwards"

    ID = Column("id", INTEGER(10, unsigned=True), nullable=False, primary_key=True)
    username = Column("username", VARCHAR(128), ForeignKey(Users.username), nullable=False, unique=True)
    forwardType = Column("forward_type", TINYINT, nullable=False, server_default="0")
    destination = Column("destination", VARCHAR(128), nullable=False)

    user = relationship(Users)

    _dictmapping_ = ((Text("forwardType", flags="patch"),
                      Text("destination", flags="patch")),
                     (Id(), Text("username")))

    CC = 0
    REDIRECT = 1

    def __init__(self, props, user, *args, **kwargs):
        self.user = user
        self.username = user.username
        self.fromdict(props)

    @validates("destination")
    def validateDestination(self, key, value, *args):
        if not formats.email.match(value):
            raise ValueError("'{}' is not a valid e-mail address".format(value))
        return value


from .domains import Domains
from . import misc, mlists, roles


Users.NTregister()
Aliases.NTregister()

if sqlalchemy.__version__.split(".") >= ["1", "4"]:
    inspect(Users).add_property("orgID", column_property(select(Domains.orgID)
                                                         .where(Domains.ID == Users.domainID).scalar_subquery()))
else:
    inspect(Users).add_property("orgID", column_property(select([Domains.orgID])
                                                         .where(Domains.ID == Users.domainID).as_scalar()))


@event.listens_for(Users, "expire")
def _User_expire(target, *args, **kwargs):
    if target is not None:
        target._propcache = None


def _dropStaleForward(connection, address):
    """Delete the forward a previous holder of the address left behind."""
    forwards, users = Forwards.__table__, Users.__table__
    if connection.execute(forwards.select().where(forwards.c.username == address)).first() is not None and \
       connection.execute(users.select().where(users.c.username == address)).first() is None:
        connection.execute(forwards.delete().where(forwards.c.username == address))


# Done at flush time, so the forward is only gone if the address really is taken
@event.listens_for(Users, "before_insert")
@event.listens_for(Users, "before_update")
def _User_newUsername(mapper, connection, target):
    if inspect(target).attrs.username.history.has_changes():
        _dropStaleForward(connection, target.username)


@event.listens_for(Aliases, "before_insert")
def _Aliases_insert(mapper, connection, target):
    _dropStaleForward(connection, target.aliasname)
