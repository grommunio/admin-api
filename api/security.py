# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2020 grommunio GmbH

from flask import request
import hashlib
import logging
import time
import jwt

from base64 import b64encode
from services import Service, ServiceUnavailableError
from tools.config import Config

from endpoints import defaultListQuery


logger = logging.getLogger("security")
_priFile = Config["security"]["jwtPrivateKeyFile"]
_pubFile = Config["security"]["jwtPublicKeyFile"]
try:
    with open(_priFile, "rb") as file:  # Private key for JWT signing
        jwtPrivkey = file.read()
    with open(_pubFile, "rb") as file:  # Public key for JWT signature verification
        jwtPubkey = file.read()
except Exception:
    import logging
    logger.warn("Could not load JWT RSA keys ('{}', '{}'), generating new...".format(_priFile, _pubFile))
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives import asymmetric, serialization as out
    import os
    jwtPrivkey = asymmetric.rsa.generate_private_key(65537, Config["security"]["rsaKeySize"], default_backend())
    jwtPubkey = jwtPrivkey.public_key()
    try:
        with open(_priFile, "wb") as priFile, open(_pubFile, "wb") as pubFile:
            priFile.write(jwtPrivkey.private_bytes(out.Encoding.PEM, out.PrivateFormat.TraditionalOpenSSL, out.NoEncryption()))
            pubFile.write(jwtPubkey.public_bytes(out.Encoding.PEM, out.PublicFormat.PKCS1))
        os.chmod(_priFile, 0o600)
    except Exception as err:
        logger.info("An exception occurred ("+type(err).__name__+"): "+" - ".join(str(arg) for arg in err.args))
        logger.error("Failed to save JWT RSA keys, logins will not persist across API restarts")


def getUser():
    """Load currently logged in user from database.

    Returns
    -------
    str
        Error message or None if successful.
    """
    if not hasattr(request, "auth"):
        return "Not authenticated"
    if "user" in request.auth:
        return
    try:
        from orm.users import Users
        user = Users.query.filter(Users.username == request.auth["claims"]["usr"]).first()
    except Exception as err:
        logger.warn("getUser() failed ({}): {}".format(type(err).__name__, " - ".join(str(arg) for arg in err.args)))
        return "Failed to get user information from database"
    if user is None:
        return "Invalid user"
    request.auth["user"] = user


def getSecurityContext(authLevel, validateCSRF=None):
    """Create security context for the request.

    Check for `jwt` cookie in the request and try to decode it. If token is valid, the claims are saved in `request.auth`

    If authentication is disabled in the configuration (security.requireAuth=False), the default security context is used
    (security.defaultContext).

    Returns
    -------
    str
        Error message or None if successful

    """
    request.auth = {}
    cookie = request.cookies.get("grommunioAuthJwt")
    if cookie is None:
        return "No token provided"
    success, val = checkToken(cookie)
    if not success:
        return val
    validateCSRF = not request.method == "GET" if validateCSRF is None else validateCSRF
    if validateCSRF and not checkCSRF(cookie):
        return "Invalid or missing CSRF token"
    request.auth["claims"] = val
    if authLevel == "user":
        return getUser()


def mkCSRF(token):
    """Generate CSRF token from JWT."""
    return b64encode(hashlib.sha3_256(token.encode("ascii")).digest()).decode("ascii")


def mkJWT(claims):
    """Generate signed JWT.

    `exp` field is automatically added if not present. Token expiration can be configured by security.jwtExpiresAfter
    (in seconds), default is one week.

    Parameters
    ----------
    claims : dict
        Claims included in the JWT

    Returns
    -------
    bytes
        Signed JWT token
    """
    from tools.config import Config
    if "exp" not in claims:
        claims["exp"] = int(time.mktime(time.gmtime())+Config["options"].get("jwtExpiresAfter", 7*24*60*60))
    token = jwt.encode(claims, jwtPrivkey, "RS256")
    return token.decode("ascii") if isinstance(token, bytes) else token


def checkCSRF(token):
    """Check validity of CSRF token.

    Parameters
    ----------
    token : str
        JWT

    Returns
    -------
    bool
        True if a valid CSRF token is present, False otherwise

    """
    return request.headers.get("X-Csrf-Token") == mkCSRF(token)


def checkToken(token):
    """Check jwt validity.

    Parameters
    ----------
    token : str
        JWT to check

    Returns
    -------
    bool
        True if valid, false otherwise
    dict / str
        Dict containing the JWT claims if successful, error message otherwise
    """
    try:
        claims = jwt.decode(token, jwtPubkey, algorithms=["RS256"])
    except jwt.ExpiredSignatureError:
        return False, "Token has expired"
    except jwt.InvalidSignatureError:
        return False, "Invalid token signature"
    except Exception:
        return False, "invalid token"
    if tokenRevoked(token):
        return False, "Token has been revoked"
    return True, claims


def _revokedKey(token):
    return "grommunio-admin:revoked:" + hashlib.sha256(token.encode("ascii")).hexdigest()


def tokenRevoked(token):
    """Check if token was revoked by a logout. Fails open if redis is unavailable."""
    revoked = False
    with Service("redis", errors=Service.SUPPRESS_ALL) as redis:
        revoked = bool(redis.exists(_revokedKey(token)))
    return revoked


def revokeToken(token):
    """Revoke token until it expires."""
    try:
        claims = jwt.decode(token, jwtPubkey, algorithms=["RS256"])
    except Exception:
        return
    ttl = int(claims.get("exp", 0) - time.time())
    if ttl > 0:
        with Service("redis", errors=Service.SUPPRESS_ALL) as redis:
            redis.setex(_revokedKey(token), ttl, 1)


def setAuthCookie(response, token):
    """Set the session cookie (not readable by scripts)."""
    expires = jwt.decode(token, options={"verify_signature": False}).get("exp")
    response.set_cookie("grommunioAuthJwt", token, expires=expires, path="/", secure=request.is_secure, httponly=True,
                        samesite="Strict")
    return response


def clearAuthCookie(response):
    response.delete_cookie("grommunioAuthJwt", path="/", secure=request.is_secure, httponly=True,
                           samesite="Strict")
    return response


def userLoginAllowed(user):
    from orm.users import Users
    from orm.roles import AdminUserRoleRelation
    return user.ID == 0 or (AdminUserRoleRelation.query.filter(AdminUserRoleRelation.userID == user.ID).count() != 0 and
                            (user.addressStatus == 0 or user.status == Users.ADMIN))


def refreshToken():
    """Refresh user token.

    Check if the current token is valid and if the current user still is allowed to login.
    """
    from orm.users import Users
    if "grommunioAuthJwt" not in request.cookies:
        return
    success, claims = checkToken(request.cookies["grommunioAuthJwt"])
    if not success:
        return
    user = Users.query.filter(Users.username == claims["usr"]).first()
    if not user or not userLoginAllowed(user):
        return
    if "exp" in claims:
        claims.pop("exp")
    return mkJWT(claims)


def loginUser(username, password):
    """Try to authenticate user.

    Parameters
    ----------
    username : str
        User e-mail address
    password : str
        Password to check

    Raises
    ------
    services.ServiceUnavailableError
        The LDAP service is not available

    Returns
    -------
    bool
        Whether authentication was successful
    str
        JWT if successful, error message otherwise.
    """
    from orm.users import Users, Altnames
    user: Users = Users.query.join(Altnames, isouter=True)\
                             .filter((Users.username == username) | (Altnames.altname == username)).first()
    if user is None:
        return False, "Invalid username or password"
    if user.externID is not None:
        try:
            with Service("ldap", user.orgID) as ldap:
                error = ldap.authUser(user.externID, password)
                if error:
                    return False, error
        except ServiceUnavailableError as err:
            logger.warning("Cannot authenticate '{}': {}".format(user.username, err.args[0]))
            raise ServiceUnavailableError("Authentication service not available")
    elif not user.chkPw(password):
        return False, "Invalid username or password"
    if not userLoginAllowed(user):
        return False, "Access denied"
    try:
        token = mkJWT({"usr": user.username})
    except Exception:
        return False, "Token generation failed"
    return True, token


def _validateAccount():
    from .errors import AuthenticationError, AuthenticationError, AccountDeactivated
    from orm.users import Users
    error = getUser()
    if error is not None:
        raise AuthenticationError(error)
    user = request.auth["user"]
    if user.ID != 0 and user.addressStatus not in [Users.NORMAL, Users.ADMIN]:
        raise AccountDeactivated("Account is shared mailbox" if user.addressStatus == Users.SHARED else "Account is deactivated")


def checkPermissions(*requested):
    """Check if current user has requested permissions.

    Parameters
    ----------
    *requested : PermissionBase
        Permissions the user needs

    Raises
    ------
    InsufficientPermissions
        At least one permission check failed
    AuthenticationError
        Account could not be verified and/or authenticated
    AccountDeactivated
        Account is marked as deactivated or shared

    Returns
    -------
    None.
    """
    from .errors import InsufficientPermissions
    _validateAccount()
    user = request.auth["user"]
    permissions = user.permissions()
    if not all(permission in permissions for permission in requested):
        raise InsufficientPermissions()



def resetDomains(account=None):
    """Check that the current user may reset passwords and get the permitted domains.

    Returns
    -------
    set
        IDs of the permitted domains, or None if not restricted
    """
    if account is None:
        _validateAccount()
    user = account or request.auth["user"]
    domainIDs = user.permissions().resetPasswdDomains()
    if domainIDs is not None and len(domainIDs) == 0:
        from .errors import InsufficientPermissions
        raise InsufficientPermissions()
    return domainIDs


def usersInPermissionScope(allowShared=False, account=None):
    domainIDs = resetDomains(account)
    from orm.users import Users
    filters = (Users.ID != 0, Users.maildir != "")
    if allowShared:
        filters += (Users.status.in_([0, 4]),)
    else:
        filters += (Users.status == 0,)
    if domainIDs is not None:
        filters += (Users.domainID.in_(domainIDs),)
    return Users.optimized_query(1).filter(*filters).all()


def checkTargetUser(user, validateAccount=False):
    """Check if current user may change the login names or credentials of a user.

    Admins must not take over accounts that hold permissions they do not have themselves.

    Parameters
    ----------
    user : orm.users.Users
        User to be changed

    Raises
    ------
    InsufficientPermissions
        The user holds permissions the current user lacks

    Returns
    -------
    None.
    """
    if validateAccount:
        _validateAccount()
    if user is None:
        raise ValueError("Invalid target user")
    from .errors import InsufficientPermissions, AuthenticationError
    current = request.auth["user"]
    if current is None:
        raise AuthenticationError()
    if user.ID != current.ID and not current.permissions().covers(user.permissions()):
        raise InsufficientPermissions("User holds permissions you do not have")
