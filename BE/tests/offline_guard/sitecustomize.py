"""Python socket guard for the isolated offline CI process tree.

Allow local fixture servers and Unix sockets. Block non-loopback Internet
addresses before connecting or resolving. Not an OS-level network sandbox.
"""
from __future__ import annotations

import ipaddress
import socket


def _local_host(host):
    if host is None or host in ("", "localhost", b"", b"localhost"):
        return
    if isinstance(host, bytes):
        host = host.decode("ascii")
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        raise OSError("offline tests: external name resolution disabled") from None
    if not ip.is_loopback:
        raise OSError("offline tests: non-loopback network disabled")


_connect = socket.socket.connect
_connect_ex = socket.socket.connect_ex
_getaddrinfo = socket.getaddrinfo


def _guard_address(sock, address):
    if sock.family in (socket.AF_INET, socket.AF_INET6):
        _local_host(address[0])


def connect(sock, address):
    _guard_address(sock, address)
    return _connect(sock, address)


def connect_ex(sock, address):
    _guard_address(sock, address)
    return _connect_ex(sock, address)


def getaddrinfo(host, *args, **kwargs):
    _local_host(host)
    return _getaddrinfo(host, *args, **kwargs)


socket.socket.connect = connect
socket.socket.connect_ex = connect_ex
socket.getaddrinfo = getaddrinfo
ACTIVE = True
