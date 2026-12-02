from __future__ import annotations

from typing import TYPE_CHECKING, TypeAlias, cast

from iterm2 import api_pb2, rpc, session
from typing_extensions import override

from ._connection_compat import _as_upstream_connection
from .it2app import _promote_wrapper
from .it2profile import Profile
from .it2selection import Selection as WrapperSelection


if TYPE_CHECKING:
    from iterm2.connection import Connection as UpstreamConnection
    from iterm2.selection import Selection as IT2Selection

    from ..core.gateway import Connection
    from .it2selection import Selection as _Selection
    from .it2tab import Tab


# TODO: Move this where it should go and perform the same refractors for the whole codebase
Selection: TypeAlias = "_Selection | IT2Selection"


class Session(session.Session):
    # name: str

    def __init__(
        self,
        connection: UpstreamConnection | Connection,
        link: api_pb2.SplitTreeNode.SplitTreeLink | None,
        summary: api_pb2.SessionSummary | None = None,
        floating: bool = False,
    ) -> None:
        super().__init__(_as_upstream_connection(connection), link, summary, floating)

    @staticmethod
    def from_upstream(upstream_session: session.Session) -> Session:
        """Promote a concrete iTerm2 session in place, preserving its state."""
        if isinstance(upstream_session, Session):
            return upstream_session
        if type(upstream_session) is not session.Session:
            raise TypeError("Expected a concrete iTerm2 Session, not a proxy or another subclass")
        return _promote_wrapper(upstream_session, Session)

    async def async_get_profile(self) -> Profile:
        session_id = self.session_id
        response: api_pb2.ServerOriginatedMessage = await rpc.async_get_profile(self.connection, session_id)
        status = response.get_profile_property_response.status
        if status == api_pb2.GetProfilePropertyResponse.Status.Value("OK"):
            return Profile(session_id, self.connection, response.get_profile_property_response.properties)
        raise rpc.RPCException(api_pb2.GetProfilePropertyResponse.Status.Name(status))

    async def async_get_selection(self) -> Selection:
        return cast("Selection", await super().async_get_selection())

    @override
    async def async_get_selection_text(self, selection: Selection | None = None) -> str:
        grid_size = self.grid_size
        if grid_size is None:
            raise rpc.RPCException("Session has no grid size (it may be buried or a proxy)")

        sel = selection
        if sel is None:
            sel = await self.async_get_selection()

        if isinstance(sel, WrapperSelection):
            return await sel.async_get_string(cast("Connection", self.connection), self.session_id, grid_size.width)
        return await sel.async_get_string(self.connection, self.session_id, grid_size.width)

    @property
    def tab(self) -> Tab | None:
        return cast(Tab | None, super().tab)
