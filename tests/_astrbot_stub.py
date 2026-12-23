from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_ROOT = PLUGIN_ROOT.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

_STUB_DATA_ROOT = Path(tempfile.mkdtemp(prefix="setu_box_test_data_"))


def get_stub_data_root() -> Path:
    return _STUB_DATA_ROOT


def install_astrbot_stubs() -> None:
    """Install lightweight offline AstrBot v4 API stubs for unit tests."""
    if "astrbot.api.star" in sys.modules:
        return

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    comp_mod = types.ModuleType("astrbot.api.message_components")
    star_mod = types.ModuleType("astrbot.api.star")

    class _Logger:
        def __init__(self) -> None:
            self.records: List[Tuple[str, str]] = []

        def debug(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            self.records.append(("debug", str(msg)))

        def info(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            self.records.append(("info", str(msg)))

        def warning(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            self.records.append(("warning", str(msg)))

        def error(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            self.records.append(("error", str(msg)))

        def exception(self, msg: Any, *args: Any, **kwargs: Any) -> None:
            self.records.append(("exception", str(msg)))

    class AstrBotConfig(dict):
        pass

    class Plain:
        def __init__(self, text: str):
            self.text = text

    class Image:
        def __init__(self, data: bytes):
            self.data = data

        @classmethod
        def fromBytes(cls, data: bytes) -> "Image":
            return cls(data)

    class File:
        def __init__(self, file: str, name: str = ""):
            self.file = file
            self.name = name

    class Node:
        def __init__(self, uin: str, name: str, content: list):
            self.uin = uin
            self.name = name
            self.content = content

    class Nodes:
        def __init__(self, nodes: list):
            self.nodes = nodes

    class MessageChain:
        def __init__(self, chain: list):
            self.chain = chain

    class _EventMessageType:
        ALL = "ALL"
        GROUP_MESSAGE = "GROUP_MESSAGE"
        PRIVATE_MESSAGE = "PRIVATE_MESSAGE"

    class _Filter:
        EventMessageType = _EventMessageType

        @staticmethod
        def command(name: str, alias=None):
            def _dec(fn):
                fn._cmd_name = name
                fn._cmd_aliases = set(alias or ())
                return fn

            return _dec

        @staticmethod
        def event_message_type(msg_type):
            def _dec(fn):
                fn._event_message_type = msg_type
                return fn

            return _dec

        @staticmethod
        def llm_tool(name: str = ""):
            def _dec(fn):
                fn._llm_tool_name = name or fn.__name__
                return fn

            return _dec

    class FakeOneBotApi:
        def __init__(self) -> None:
            self.actions: List[Tuple[str, Dict[str, Any]]] = []
            self._next_msg_id = 10001

        async def call_action(self, action: str, **kwargs: Any) -> Dict[str, Any]:
            self.actions.append((action, dict(kwargs)))
            if action in {"send_group_msg", "send_private_msg", "send_group_forward_msg"}:
                mid = self._next_msg_id
                self._next_msg_id += 1
                return {"message_id": mid}
            return {"status": "ok"}

    class FakeBot:
        def __init__(self) -> None:
            self.api = FakeOneBotApi()

    class AstrMessageEvent:
        def __init__(
            self,
            message: str,
            *,
            platform: str = "aiocqhttp",
            self_id: str = "999999",
            group_id: str = "10086",
            user_id: str = "20001",
            umo: Optional[str] = None,
            admin: bool = False,
            bot: Optional[Any] = None,
            send_return_msg_id: Optional[int] = None,
        ):
            self._message = message
            self._platform = platform
            self._self_id = self_id
            self._group_id = group_id
            self._user_id = user_id
            self.unified_msg_origin = umo or (
                f"{platform}:GroupMessage:{group_id}" if group_id else f"{platform}:FriendMessage:{user_id}"
            )
            self._admin = admin
            self.bot = bot
            self._send_return_msg_id = send_return_msg_id
            self.sent_chains: List[MessageChain] = []
            self.stopped = False

        def get_message_str(self) -> str:
            return self._message

        def get_platform_name(self) -> str:
            return self._platform

        def get_self_id(self) -> str:
            return self._self_id

        def get_group_id(self) -> str:
            return self._group_id

        def get_sender_id(self) -> str:
            return self._user_id

        def is_admin(self) -> bool:
            return self._admin

        def stop_event(self) -> None:
            self.stopped = True

        def plain_result(self, text: str):
            return ("plain", text)

        def chain_result(self, chain: list):
            return ("chain", chain)

        async def send(self, chain: MessageChain):
            self.sent_chains.append(chain)
            if self._send_return_msg_id is not None:
                mid = self._send_return_msg_id
                self._send_return_msg_id += 1
                return {"message_id": mid}
            return None

    class Context:
        def __init__(self) -> None:
            self.web_routes: Dict[str, Tuple[Callable, List[str], str]] = {}

        def register_web_api(self, path: str, handler: Callable, methods: List[str], desc: str = "") -> None:
            self.web_routes[path] = (handler, list(methods), desc)

    class Star:
        def __init__(self, context: Context):
            self.context = context

    class StarTools:
        @staticmethod
        def get_data_dir(plugin_name: str = "astrbot_plugin_setu_box") -> Path:
            p = _STUB_DATA_ROOT / plugin_name
            p.mkdir(parents=True, exist_ok=True)
            return p

    api_mod.AstrBotConfig = AstrBotConfig
    api_mod.logger = _Logger()
    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.MessageChain = MessageChain
    event_mod.filter = _Filter
    event_mod.FakeBot = FakeBot
    comp_mod.Plain = Plain
    comp_mod.Image = Image
    comp_mod.File = File
    comp_mod.Node = Node
    comp_mod.Nodes = Nodes
    star_mod.Context = Context
    star_mod.Star = Star
    star_mod.StarTools = StarTools

    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.message_components"] = comp_mod
    sys.modules["astrbot.api.star"] = star_mod
