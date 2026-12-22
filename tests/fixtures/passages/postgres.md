November 19, 2026: [PostgreSQL 19 Released!](https://en.wikipedia.org/about/news/postgresql-19-released-3449/)

[Documentation](https://en.wikipedia.org/docs/ "Documentation") → [PostgreSQL 19](https://en.wikipedia.org/docs/19/index.html)

Supported Versions:
[Current](https://en.wikipedia.org/docs/current/runtime-config-connection.html "PostgreSQL 19 - 19.3. Connections and Authentication")
([19](https://en.wikipedia.org/docs/19/runtime-config-connection.html "PostgreSQL 19 - 19.3. Connections and Authentication"))
/
[18](https://en.wikipedia.org/docs/18/runtime-config-connection.html "PostgreSQL 18 - 19.3. Connections and Authentication")
/
[17](https://en.wikipedia.org/docs/17/runtime-config-connection.html "PostgreSQL 17 - 19.3. Connections and Authentication")
/
[16](https://en.wikipedia.org/docs/16/runtime-config-connection.html "PostgreSQL 16 - 19.3. Connections and Authentication")
/
[15](https://en.wikipedia.org/docs/15/runtime-config-connection.html "PostgreSQL 15 - 19.3. Connections and Authentication")

Development Versions:
[devel](https://en.wikipedia.org/docs/devel/runtime-config-connection.html "PostgreSQL devel - 19.3. Connections and Authentication")

Unsupported versions:
[14](https://en.wikipedia.org/docs/14/runtime-config-connection.html "PostgreSQL 14 - 19.3. Connections and Authentication")
/
[13](https://en.wikipedia.org/docs/13/runtime-config-connection.html "PostgreSQL 13 - 19.3. Connections and Authentication")
/
[12](https://en.wikipedia.org/docs/12/runtime-config-connection.html "PostgreSQL 12 - 19.3. Connections and Authentication")
/
[11](https://en.wikipedia.org/docs/11/runtime-config-connection.html "PostgreSQL 11 - 19.3. Connections and Authentication")
/
[10](https://en.wikipedia.org/docs/10/runtime-config-connection.html "PostgreSQL 10 - 19.3. Connections and Authentication")
/
[9.6](https://en.wikipedia.org/docs/9.6/runtime-config-connection.html "PostgreSQL 9.6 - 19.3. Connections and Authentication")
/
[9.5](https://en.wikipedia.org/docs/9.5/runtime-config-connection.html "PostgreSQL 9.5 - 19.3. Connections and Authentication")
/
[9.4](https://en.wikipedia.org/docs/9.4/runtime-config-connection.html "PostgreSQL 9.4 - 19.3. Connections and Authentication")
/
[9.3](https://en.wikipedia.org/docs/9.3/runtime-config-connection.html "PostgreSQL 9.3 - 19.3. Connections and Authentication")
/
[9.2](https://en.wikipedia.org/docs/9.2/runtime-config-connection.html "PostgreSQL 9.2 - 19.3. Connections and Authentication")
/
[9.1](https://en.wikipedia.org/docs/9.1/runtime-config-connection.html "PostgreSQL 9.1 - 19.3. Connections and Authentication")
/
[9.0](https://en.wikipedia.org/docs/9.0/runtime-config-connection.html "PostgreSQL 9.0 - 19.3. Connections and Authentication")
/
[8.4](https://en.wikipedia.org/docs/8.4/runtime-config-connection.html "PostgreSQL 8.4 - 19.3. Connections and Authentication")
/
[8.3](https://en.wikipedia.org/docs/8.3/runtime-config-connection.html "PostgreSQL 8.3 - 19.3. Connections and Authentication")
/
[8.2](https://en.wikipedia.org/docs/8.2/runtime-config-connection.html "PostgreSQL 8.2 - 19.3. Connections and Authentication")
/
[8.1](https://en.wikipedia.org/docs/8.1/runtime-config-connection.html "PostgreSQL 8.1 - 19.3. Connections and Authentication")

| 19.3. Connections and Authentication | | | | |
| --- | --- | --- | --- | --- |
| [Prev](https://en.wikipedia.org/wiki/runtime-config-file-locations.html "19.2. File Locations") | [Up](https://en.wikipedia.org/wiki/runtime-config.html "Chapter 19. Server Configuration") | Chapter 19. Server Configuration | [Home](https://en.wikipedia.org/wiki/index.html "PostgreSQL 19.0 Documentation") | [Next](https://en.wikipedia.org/wiki/runtime-config-resource.html "19.4. Resource Consumption") |

---

## 19.3. Connections and Authentication

[19.3.1. Connection Settings](https://en.wikipedia.org/wiki/runtime-config-connection.html#RUNTIME-CONFIG-CONNECTION-SETTINGS)

[19.3.2. TCP Settings](https://en.wikipedia.org/wiki/runtime-config-connection.html#RUNTIME-CONFIG-TCP-SETTINGS)

[19.3.3. Authentication](https://en.wikipedia.org/wiki/runtime-config-connection.html#RUNTIME-CONFIG-CONNECTION-AUTHENTICATION)

[19.3.4. SSL](https://en.wikipedia.org/wiki/runtime-config-connection.html#RUNTIME-CONFIG-CONNECTION-SSL)

### 19.3.1. Connection Settings

`listen_addresses` (`string`)
:   Specifies the TCP/IP address(es) on which the server is to listen for connections from client applications. The value takes the form of a comma-separated list of host names and/or numeric IP addresses. The special entry `*` corresponds to all available IP interfaces. The entry `0.0.0.0` allows listening for all IPv4 addresses and `::` allows listening for all IPv6 addresses. If the list is empty, the server does not listen on any IP interface at all, in which case only Unix-domain sockets can be used to connect to it. If the list is not empty, the server will start if it can listen on at least one TCP/IP address. A warning will be emitted for any TCP/IP address which cannot be opened. The default value is localhost, which allows only local TCP/IP “loopback” connections to be made.

    While client authentication ([Chapter 20](https://en.wikipedia.org/wiki/client-authentication.html "Chapter 20. Client Authentication")) allows fine-grained control over who can access the server, `listen_addresses` controls which interfaces accept connection attempts, which can help prevent repeated malicious connection requests on insecure network interfaces. This parameter can only be set at server start.

`port` (`integer`)
:   The TCP port the server listens on; 5432 by default. Note that the same port number is used for all IP addresses the server listens on. This parameter can only be set at server start.

`max_connections` (`integer`)
:   Determines the maximum number of concurrent connections to the database server. The default is typically 100 connections, but might be less if your kernel settings will not support it (as determined during initdb). This parameter can only be set at server start.

    PostgreSQL sizes certain resources based directly on the value of `max_connections`. Increasing its value leads to higher allocation of those resources, including shared memory.

    When running a standby server, you must set this parameter to the same or higher value than on the primary server. Otherwise, queries will not be allowed in the standby server.

`reserved_connections` (`integer`)
:   Determines the number of connection “slots” that are reserved for connections by roles with privileges of the [pg\_use\_reserved\_connections](https://en.wikipedia.org/wiki/predefined-roles.html#PREDEFINED-ROLE-PG-USE-RESERVED-CONNECTIONS) role. Whenever the number of free connection slots is greater than [superuser\_reserved\_connections](https://en.wikipedia.org/wiki/runtime-config-connection.html#GUC-SUPERUSER-RESERVED-CONNECTIONS) but less than or equal to the sum of `superuser_reserved_connections` and `reserved_connections`, new connections will be accepted only for superusers and roles with privileges of `pg_use_reserved_connections`. If `superuser_reserved_connections` or fewer connection slots are available, new connections will be accepted only for superusers.

    The default value is zero connections. The value must be less than `max_connections` minus `superuser_reserved_connections`. This parameter can only be set at server start.

`superuser_reserved_connections` (`integer`)
:   Determines the number of connection “slots” that are reserved for connections by PostgreSQL superusers. At most [max\_connections](https://en.wikipedia.org/wiki/runtime-config-connection.html#GUC-MAX-CONNECTIONS) connections can ever be active simultaneously. Whenever the number of active concurrent connections is at least `max_connections` minus `superuser_reserved_connections`, new connections will be accepted only for superusers. The connection slots reserved by this parameter are intended as final reserve for emergency use after the slots reserved by [reserved\_connections](https://en.wikipedia.org/wiki/runtime-config-connection.html#GUC-RESERVED-CONNECTIONS) have been exhausted.

    The default value is three connections. The value must be less than `max_connections` minus `reserved_connections`. This parameter can only be set at server start.

`unix_socket_directories` (`string`)
:   Specifies the directory of the Unix-domain socket(s) on which the server is to listen for connections from client applications. Multiple sockets can be created by listing multiple directories separated by commas. Whitespace between entries is ignored; surround a directory name with double quotes if you need to include whitespace or commas in the name. An empty value specifies not listening on any Unix-domain sockets, in which case only TCP/IP sockets can be used to connect to the server.

    A value that starts with `@` specifies that a Unix-domain socket in the abstract namespace should be created (currently supported on Linux only). In that case, this value does not specify a “directory” but a prefix from which the actual socket name is computed in the same manner as for the file-system namespace. While the abstract socket name prefix can be chosen freely, since it is not a file-system location, the convention is to nonetheless use file-system-like values such as `@/tmp`.

    The default value is normally `/tmp`, but that can be changed at build time. On Windows, the default is empty, which means no Unix-domain socket is created by default. This parameter can only be set at server start.

    In addition to the socket file itself, which is named `.s.PGSQL.nnnn` where *`nnnn`* is the server's port number, an ordinary file named `.s.PGSQL.nnnn.lock` will be created in each of the `unix_socket_directories` directories. Neither file should ever be removed manually. For sockets in the abstract namespace, no lock file is created.

`unix_socket_group` (`string`)
:   Sets the owning group of the Unix-domain socket(s). (The owning user of the sockets is always the user that starts the server.) In combination with the parameter `unix_socket_permissions` this can be used as an additional access control mechanism for Unix-domain connections. By default this is the empty string, which uses the default group of the server user. This parameter can only be set at server start.

    This parameter is not supported on Windows. Any setting will be ignored. Also, sockets in the abstract namespace have no file owner, so this setting is also ignored in that case.

`unix_socket_permissions` (`integer`)
:   Sets the access permissions of the Unix-domain socket(s). Unix-domain sockets use the usual Unix file system permission set. The parameter value is expected to be a numeric mode specified in the format accepted by the `chmod` and `umask` system calls. (To use the customary octal format the number must start with a `0` (zero).)

    The default permissions are `0777`, meaning anyone can connect. Reasonable alternatives are `0770` (only user and group, see also `unix_socket_group`) and `0700` (only user). (Note that for a Unix-domain socket, only write permission matters, so there is no point in setting or revoking read or execute permissions.)

### 19.3.2. TCP Settings

`tcp_keepalives_idle` (`integer`)

### 19.3.3. Authentication

`authentication_timeout` (`integer`)

### 19.3.4. SSL

See [Section 18.9](https://en.wikipedia.org/wiki/ssl-tcp.html "18.9. Secure TCP/IP Connections with SSL") for more information about setting up SSL. The configuration parameters for controlling transfer encryption using TLS protocols are named `ssl` for historic reasons, even though support for the SSL protocol has been deprecated. SSL is in this context used interchangeably with TLS.

`ssl` (`boolean`)

## Submit correction

If you see anything in the documentation that is not correct, does not match
your experience with the particular feature or requires further clarification,
please use
[this form](https://en.wikipedia.org/account/comments/new/19/runtime-config-connection.html/)
to report a documentation issue.
