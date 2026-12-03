# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2020 grommunio GmbH

from . import Cli

from argparse import ArgumentParser

import random
import string
from datetime import datetime

passwordChars = string.ascii_letters+string.digits+'!"#$%&()*+-/;<=>?[]_{|}~'
defaultPassLength = 16


def mkPasswd(length=None):
    """Generate random password.

    Parameters
    ----------
    length : int, optional
        Length of the password. The default is `defaultPassLength` (16).

    Returns
    -------
    str
        String containing the password.
    """
    return "".join(random.choices(passwordChars, k=length or defaultPassLength))


def createAdmin():
    """Create admin user.

    Returns
    -------
    admin : Users
        The admin user object
    adminPass : str
        Clear text password
    """
    from orm.users import Users
    adminPass = mkPasswd()
    admin = Users(None)
    admin.ID = 0
    admin.username = "admin"
    admin.realName = "System Administrator"
    admin.domainID = 0
    admin.password = adminPass
    admin.maxSize = 0
    admin.createDay = datetime.now()
    return admin, adminPass


def _passwdParserSetup(subp: ArgumentParser):
    subp.add_argument("user", nargs="?", action="store", type=str,
                      help="User to change the password of. If omitted, set password of system administrator.")
    subp.add_argument("--auto", "-a", action="store_true", help="Automatically generate password.")
    subp.add_argument("--length", "-l", action="store", type=int, default=defaultPassLength,
                      help="Length of auto-generated password (default {})".format(defaultPassLength))
    subp.add_argument("--password", "-p", action="store", type=str,
                      help="New password. Unsafe on multi-user hosts: the value is visible to any local user in the "
                           "process list for as long as the command runs. Prefer --password-stdin.")
    subp.add_argument("--password-stdin", action="store_true",
                      help="Read the new password from the first line of stdin. "
                           "If none of -p, -a or --password-stdin are given, the password is set interactively.")


@Cli.command("passwd", _passwdParserSetup, help="User password management")
def setUserPassword(args):
    cli = args._cli
    cli.require("DB")
    from orm.users import DB, Users
    import orm.roles
    if args.user is not None:
        from .common import userCandidates
        users = userCandidates(args.user).all()
        if len(users) == 0:
            cli.print(cli.col("User '{}' not found.".format(args.user), "yellow"))
            return 1
        if len(users) != 1:
            cli.print(cli.col("'{}' is ambiguous.".format(args.user), "yellow"))
            return 1
        user = users[0]
        if user.externID is not None:
            cli.print(cli.col("Cannot change password of LDAP user", "yellow"))
            return 2
    else:
        user = Users.query.filter(Users.ID == 0).first()
        if user is None:
            from sqlalchemy import text
            cli.print("System admin user not found, creating...")
            DB.session.execute(text("SET sql_mode='NO_AUTO_VALUE_ON_ZERO';"))
            user, _ = createAdmin()
            DB.session.add(user)
    cli.print("Setting password for user '{}'".format(user.username))
    if args.auto:
        password = mkPasswd(args.length)
        cli.print("New password is "+cli.col(password, attrs=["bold"]))
    elif args.password_stdin:
        if cli.stdin is None:
            cli.print(cli.col("Password input required but stdin is not available.", "yellow"))
            return 5
        password = cli.stdin.readline()
        if password.endswith("\n"):
            password = password[:-1]
        if password.endswith("\r"):
            password = password[:-1]
        if password == "":
            cli.print(cli.col("No password received on stdin, aborting.", "yellow"))
            return 5
    elif args.password is not None:
        password = args.password
    else:
        try:
            password = cli.input("Password: ", secret=True)
            if cli.input("Retype password: ", secret=True) != password:
                cli.print(cli.col("Passwords do not match, aborting.", "yellow"))
                return 3
        except (KeyboardInterrupt, EOFError):
            cli.print(cli.col("\nAborted.", "yellow"))
            return 4
    try:
        user.password = password
    except ValueError as err:
        cli.print(cli.col(err.args[0], "yellow"))
        return 6
    DB.session.commit()
    cli.print("Password updated")
