"""Tests for the SSH connection of the installer."""

import asyncssh
import pytest

from homeassistant.core import HomeAssistant

from custom_components.proxmox_host_monitor import installer


@pytest.fixture
async def server(request, socket_enabled):
    """Run a local SSH server that records the passwords it receives."""
    passwords: list[str] = []
    options = getattr(request, "param", {})

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username: str) -> bool:
            return True

        def password_auth_supported(self) -> bool:
            return options.get("password", True)

        def kbdint_auth_supported(self) -> bool:
            return False

        def public_key_auth_supported(self) -> bool:
            return True

        def validate_password(self, username: str, password: str) -> bool:
            passwords.append(password)
            return options.get("accept", True)

    async def handle(process: asyncssh.SSHServerProcess) -> None:
        await process.stdin.read()
        process.stdout.write("own\tProxmox Host Monitor\t/x\n")
        process.exit(0)

    key = asyncssh.generate_private_key("ssh-ed25519")
    listener = await asyncssh.create_server(
        Server, "127.0.0.1", 0, server_host_keys=[key], process_factory=handle
    )
    yield listener.sockets[0].getsockname()[1], key.get_fingerprint(), passwords
    listener.close()
    await listener.wait_closed()


def _target(port: int, host_key: str | None) -> installer.SSHTarget:
    return installer.SSHTarget("127.0.0.1", port, "root", "test-password", host_key)


async def test_known_and_first_host_key(hass: HomeAssistant, server) -> None:
    """The first key is remembered and accepted again."""
    port, fingerprint, passwords = server
    await hass.config.async_update(internal_url="http://192.0.2.1:8123")
    for host_key in (None, fingerprint):
        items, seen = await installer.async_check_via_ssh(hass, "abc", _target(port, host_key))
        assert seen == fingerprint
        assert [item.kind for item in items] == ["own"]
    assert passwords == ["test-password"] * 2


async def test_changed_host_key_gets_no_password(hass: HomeAssistant, server) -> None:
    """A host with another key never receives the password."""
    port, fingerprint, passwords = server
    await hass.config.async_update(internal_url="http://192.0.2.1:8123")
    with pytest.raises(installer.InstallError) as err:
        await installer.async_check_via_ssh(hass, "abc", _target(port, "SHA256:other"))
    assert err.value.reason == "host_key_mismatch"
    assert err.value.details == fingerprint
    assert passwords == []


@pytest.mark.parametrize(
    ("server", "reason"),
    [({"accept": False}, "invalid_auth"), ({"password": False}, "password_not_accepted")],
    indirect=["server"],
)
async def test_rejected_login(hass: HomeAssistant, server, reason: str) -> None:
    """A wrong password is told from a host that accepts no passwords."""
    port, _, _ = server
    await hass.config.async_update(internal_url="http://192.0.2.1:8123")
    with pytest.raises(installer.InstallError) as err:
        await installer.async_check_via_ssh(hass, "abc", _target(port, None))
    assert err.value.reason == reason
