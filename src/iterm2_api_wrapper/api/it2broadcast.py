from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

import iterm2
import iterm2.api_pb2
from typing_extensions import override

from ._connection_compat import _as_upstream_connection
from .it2app import _promote_wrapper, async_get_app
from .it2session import Session


if TYPE_CHECKING:
    from ..core.gateway import Connection


class BroadcastDomain(iterm2.BroadcastDomain):
    @property
    @override
    def sessions(self) -> list[Session]:  # pyright: ignore[reportIncompatibleMethodOverride]
        """Return a fresh list of concrete wrapper sessions."""
        return [Session.from_upstream(member) for member in super().sessions]


async def async_get_broadcast_domain_ids(connection: Connection) -> tuple[tuple[str, ...], ...]:
    """Snapshot exactly the membership reported by iTerm2, without resolving sessions."""
    response = await iterm2.rpc.async_get_broadcast_domains(_as_upstream_connection(connection))
    return tuple(tuple(domain.session_ids) for domain in response.get_broadcast_domains_response.broadcast_domains)


async def async_set_broadcast_domain_ids(connection: Connection, domains: Iterable[Iterable[str]]) -> None:
    """Replace iTerm2's global broadcast domain membership."""
    response = await iterm2.rpc.async_set_broadcast_domains(_as_upstream_connection(connection), domains)
    status = response.set_broadcast_domains_response.status
    if status != iterm2.api_pb2.SetBroadcastDomainsResponse.Status.OK:
        raise iterm2.rpc.RPCException(iterm2.api_pb2.SetBroadcastDomainsResponse.Status.Name(status))


async def async_set_broadcast_domains(connection: Connection, broadcast_domains: list[BroadcastDomain]) -> None:
    """Sets the current set of broadcast domains.

    :param connection: The connection to iTerm2.
    :type connection: :class:`Connection`
    :param broadcast_domains: The new collection of broadcast domains.
    :type broadcast_domains: list[:class:`BroadcastDomain`]

    .. seealso:: Example ":ref:`enable_broadcasting_example`"
    """
    await async_set_broadcast_domain_ids(
        connection, [[session.session_id for session in domain.sessions] for domain in broadcast_domains]
    )


async def async_get_broadcast_domains(connection: Connection) -> list[BroadcastDomain]:
    """Fetches the current broadcast domains.

    :param connection: The connection to iTerm2.
    :type connection: :class:`Connection`
    """
    app = await async_get_app(connection)
    response: iterm2.api_pb2.ServerOriginatedMessage = await iterm2.rpc.async_get_broadcast_domains(
        _as_upstream_connection(connection)
    )
    domains: list[iterm2.BroadcastDomain] = app.parse_broadcast_domains(
        response.get_broadcast_domains_response.broadcast_domains
    )
    return [_promote_wrapper(domain, BroadcastDomain) for domain in domains]
