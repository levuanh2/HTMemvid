"""Network refusal fixture for the independent synthetic QA files only."""
import socket

import pytest


@pytest.fixture(autouse=True)
def codex_offline_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("independent synthetic QA forbids network connections")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
