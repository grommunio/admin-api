# Configuring the API #
## General aspects ##
### How it works ###
Any YAML file placed in this directory will automatically be added to the configuration.
Files are read in alphabetical order. The parameters are updated using the following rules:
- If no parameter with this name exists, it is added
- If a parameter with this name already exists and
    - both are lists, they are concatenated
    - both are objects, they are merged
    - neither of the previous is true, it is overwritten.

## Available parameters ##
### Logging ###
(Changed in version `1.2`: The old, direct, configuration of the python logging has been removed.)  
Options regarding logging can be specified in the logging object. Currently only the log levels can be adjusted.  
Possible parameters:
- `level` (`int` or `string`, default: `WARNING`): Default log level (possible values are `DEBUG`, `INFO`, `WARNING`, `ERROR` and `CRITICAL`)
- `loggers` (`object`, default: `{}`): Associative array containing options for specific loggers

### Audit ###
Audit logging is configured by the `audit` object. Possible parameters:
- `enabled` (`boolean`, default: `false`): Log every change made through the API or CLI, all logins and denied requests. Lines go to syslog (facility `authpriv`, identifier `grommunio-admin`) and start with `admin-audit:`, e.g. `journalctl -t grommunio-admin`. Passwords and other secrets are never logged.

### Chat ###
Parameters necessary to make the grommunio-chat management work can be configured in the `chat` object.  
Possible parameters:
- `connection` (`object`): Parameters for connecting to the grommunio-chat API. See [Mattermost Driver](https://pypi.org/project/mattermostdriver/) for possible parameters. `request_timeout` defaults to `10` seconds.

### Database ###
Parameters necessary for database connection can be configured by the `DB` object.  
Possible parameters:
- `user` (`string`): User for database access
- `pass` (`string`): Password for user authentication
- `database` (`string`): Name of the database to connect to
- `host` (`string`, default: `127.0.0.1`): Host the database runs on
- `port` (`int`, default: `3306`): Port the database server runs on
- `sessionTimeout` (`int`, default: `28800`): Time in seconds after which database connection closed by the server and a new one is needed

### OpenAPI ###
The behavior of the OpenAPI validation can be configured by the `openapi` object.  
Possible parameters:
- `validateRequest` (`boolean`, default: `true`): Whether request validation is enforced. If set to `true`, an invalid request will generate a HTTP 400 response. If set to `false`, the error will only be logged, but the request will be processed.
- `validateResponse` (`boolean`, default: `true`): Whether response validation is enforced. If set to `true`, an invalid response will be replaced by a HTTP 500 response. If set to `false`, the error will only be logged and the invalid response is returned anyway.

### Logs ###
grommunio-admin can provide access to journald logs through the API. Accessible log files can be configured in the `logs` object.
Each entry in the `logs` object describes a log file. The name of the entry is the name used to access the file through the API.  
Possible parameters for each entry:
- `source` (`string`, required): Name of the systemd unit  

### Managed Configurations ###
Some configurations can be managed by grommunio-admin. Parameters can be configured by the `mconf` object.  
Possible parameters:
- `fileUid` (`string` or `int`): If set, change ownership of created configuration files to this user. Defaults to `options.fileUid` if omitted
- `fileGid` (`string` or `int`): If set, change ownership of created configuration files to this group. Defaults to `options.fileGid` if omitted
- `filePermissions` (`int`): If set, change file permissions of created configuration files to this bitmask. Defaults to `options.filePermissions` if omitted
- `ldapPath` (`string`): Path to the LDAP configuration file
- `authmgrPath` (`string`): Path to the authmgr configuration file

### OIDC ###
Single sign-on with an OpenID Connect provider (authorization code flow) can be enabled in the `oidc` object.
grommunio-auth writes this section to `conf.d/oidc.yaml` when the `grommunio-admin` client is set up.
The login is only offered over HTTPS, and only on the host of the `redirectUri` if one is configured.  
Possible parameters:
- `enabled` (`boolean`, default: `false`): Offer single sign-on login
- `issuer` (`string`): Issuer URL of the provider, e.g. `https://mail.example.com/auth/realms/grommunio`. The discovery document is fetched from `<issuer>/.well-known/openid-configuration`
- `clientId` (`string`): Client ID registered with the provider
- `clientSecret` (`string`): Client secret
- `scope` (`string`, default: `openid email profile`): Scopes to request
- `usernameClaim` (`string`, default: `preferred_username`): ID token claim containing the grommunio username or alias
- `redirectUri` (`string`, default: `https://<host>/api/v1/login/oidc/callback`): Callback URL registered with the provider. Set by grommunio-auth to the admin portal URL

### Security ###
Parameters regarding security and authentication can be configured by the `security` object.  
Possible parameters:
- `jwtPrivateKeyFile` (`string`, default: `res/jwt-privkey.pem`): Path to the private RSA key file
- `jwtPublicKeyFile` (`string`, default: `res/jwt-pubkey.pem`): Path to the public RSA key file

### Sync ###
Some parameters determining how grommunio-admin connects to grommunio-sync can be adjusted in the `sync` object.  
Possible parameters:
- `host` (`string`, default `127.0.0.1`): Host running the Redis instance
- `port` (`int`, default `6379`): Port the Redis instance is listening on
- `db` (`string`, default `0`): Name of the Redis database
- `password` (`string`, default ``): Password to connect with
- `topTimestampKey` (`string`, default `grommunio-sync:topenabledat`): Key to write the current timestamp to
- `topdataKey` (`string`, default `grommunio-sync:topdata`): Key containing the top data hash
- `topExpireEnded` (`int`, default `20`): Time (in seconds) after which ended processes are removed
- `topExpireUpdate` (`int`, default `120`): Time (in seconds) since the last update after which processes are removed
- `syncStateFolder` (`string`, default `GS-SyncState`): Sub-folder containing the device sync states
- `policyHosts` (`list of strings`, default `["127.0.0.1", "localhost"]`): List of hosts that have unauthenticated access to user policies
- `defaultPolicy` (`object`): Overrides for the default Active Sync policy. For available values and defaults see `res/config.yaml`.

### TasQ ###
The TasQ server can be configured with the `tasq` object.  
Possible parameters:
- `disabled` (`boolean`, default: `false`): Disable automatic startup
- `workers` (`integer`, default: `1`): Number of workers to start

### Options ###
Further parameters can be set in the `options` object:  
- `dataPath` (`string`, default: `/usr/share/grommunio-admin-common`): Directory where shared resources used by grommunio modules are stored
- `portrait` (`string`, default: `portrait.jpg`): File containing the default portrait image, relative to `dataPath`
- `domainStoreRatio` (`int`, default: `10`): Mysterious storage factor for `domain.maxSize`
- `domainPrefix` (`string`, default: `/var/lib/gromox/domain/`): Directory on the mailbox servers in which the stores of domains are created
- `userPrefix` (`string`, default: `/var/lib/gromox/user/`): Directory on the mailbox servers in which the stores of users are created. Must not overlap with `domainPrefix`
- `serverExplicitMount` (`boolean`, default: `false`): Create the stores in a subdirectory of the prefix that is named like their homeserver
- `domainStorageLevels` (`int`, default: `1`): Depth below `domainPrefix` at which `grommunio-admin fs clean` expects the domain directories, one more with `serverExplicitMount`
- `userStorageLevels` (`int`, default: `2`): Depth below `userPrefix` at which `grommunio-admin fs clean` expects the user directories, one more with `serverExplicitMount`
- `exmdbHost` (`string`, default: `::1`): Host of the exmdb service used for users and domains without homeserver
- `exmdbPort` (`string`, default: `5000`): Port of the exmdb service of the mailbox servers
- `midbHost` (`string`, default: `::1`): Host of the midb service used for users without homeserver, and as fallback for the others
- `midbPort` (`int`, default: `5555`): Port of the midb service of the mailbox servers
- `fileUid` (`string` or `int`): If set, change ownership of created files to this user
- `fileGid` (`string` or `int`): If set, change ownership of created files to this group
- `filePermissions` (`int`): If set, change file permissions of any created files to this bitmask
- `antispamUrl` (`string`, default: `http://localhost:11334`): URL of the grommunio-antispam backend
- `antispamEndpoints` (`list of strings`, default: `["stat", "graph", "errors"]`): List of allowed endpoints to proxy to grommunio-antispam
- `vhosts` (`object`, default: `{}`): Name -> URL mapping of nginx VHost status endpoints
- `ldapTlsVerify` (`string`, default: `auto`): Verify LDAP server certificates (`ldaps://` and STARTTLS). `auto` follows `TLS_REQCERT` in `/etc/openldap/ldap.conf` (or `/etc/ldap/ldap.conf`) the same way gromox does, i.e. verify unless set to `never` or `allow`. `always` and `never` override it.
- `ldapCACert` (`string`): CA file used to verify LDAP server certificates. Default is `TLS_CACERT`/`TLS_CACERTDIR` from ldap.conf, else the system trust store.

## Mailbox servers on other hosts ##
Mailbox stores are created, removed and accessed through the exmdb service of their mailbox server. That is the homeserver of the user or domain, or `options.exmdbHost` if it has none. The API does not have to run on a mailbox server.

Every mailbox server needs:
- gromox newer than 3.13, which offers the exmdb requests `create_store` and `delete_store`
- write permission for the `gromox` user in `userPrefix` and `domainPrefix`, with `serverExplicitMount` in their subdirectory named like the server

A mailbox server on another host than the API also needs:
- `exmdb_listen` in `gromox.cfg` with an address the API host can reach
- `exmdb_hosts_allow` in `exmdb_provider.cfg` with the address of the API host, IPv4 written as `::ffff:192.0.2.10`
- `[::1]:5000` and `::1` kept in these two directives, as a configured value replaces the default
- its `host_id` as `hostname` in the server list, resolvable on the API host
- optionally the same for midb with `midb_listen` in `gromox.cfg` and `midb_hosts_allow` in `midb.cfg`. Otherwise the deletion of a user may wait until midb releases the mailbox

exmdb and midb do not authenticate clients. Every allowed host has access to all mailboxes.

Limited to the local host:
- reload of the gromox services after changes to users, aliases and domains. Other servers pick these up when their caches expire
- `grommunio-admin fs`
- `grommunio-admin mconf`, control of services, logs and mail queues
