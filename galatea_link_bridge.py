# Galatea Link 远程桥接模块，负责通过 HTTP 和 WebSocket 对接独立 Link 服务

from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping

import aiohttp


VALID_INTERVENTION_MODES = {"core_only", "llm_only", "llm_review", "hybrid"}
Notifier = Callable[[str, str], Awaitable[None]]
DecisionHandler = Callable[[str, Mapping[str, Any]], Awaitable[None]]
GameChatHandler = Callable[[str, Mapping[str, Any]], Awaitable[None]]
DuelSummaryHandler = Callable[[str, Mapping[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class GalateaBridgeSettings:
    enabled: bool
    base_url: str
    api_token: str
    api_token_env: str
    request_timeout: float
    reconnect_delay: float
    forward_game_chat: bool
    forward_lifecycle_events: bool
    forward_decision_errors: bool
    forward_chat_suggestions: bool
    remote_agent_enabled: bool
    agent_game_chat_enabled: bool
    inject_duel_summary: bool
    allow_agent_deck_edit: bool
    auto_connect: bool
    instance_name: str
    heartbeat_interval: float

    # 从 AstrBot 插件配置构建远程桥接设置
    @classmethod
    def from_mapping(cls, config: Mapping[str, Any] | None) -> "GalateaBridgeSettings":
        root = config if isinstance(config, Mapping) else {}
        section = root.get("galatea_link", {})
        if not isinstance(section, Mapping):
            section = {}
        base_url = str(
            section.get("base_url", "http://127.0.0.1:8765")
        ).strip().rstrip("/")
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("Galatea Link 地址必须使用 http:// 或 https://")
        request_timeout = float(section.get("request_timeout", 15.0))
        reconnect_delay = float(section.get("reconnect_delay", 3.0))
        if request_timeout <= 0:
            raise ValueError("Galatea Link 请求超时必须大于 0")
        if reconnect_delay < 0.5:
            raise ValueError("Galatea Link 重连间隔不能小于 0.5 秒")
        heartbeat_interval = float(section.get("heartbeat_interval", 10.0))
        if not 3.0 <= heartbeat_interval <= 30.0:
            raise ValueError("Galatea Link 心跳间隔必须位于 3 到 30 秒")
        instance_name = str(section.get("instance_name", "AstrBot")).strip()
        if not instance_name or len(instance_name) > 100:
            raise ValueError("AstrBot 实例名称不能为空且不能超过 100 字符")
        return cls(
            enabled=bool(section.get("enabled", False)),
            base_url=base_url,
            api_token=str(section.get("api_token", "")).strip(),
            api_token_env=str(
                section.get("api_token_env", "GALATEA_LINK_API_TOKEN")
            ).strip(),
            request_timeout=request_timeout,
            reconnect_delay=reconnect_delay,
            forward_game_chat=bool(section.get("forward_game_chat", True)),
            forward_lifecycle_events=bool(
                section.get("forward_lifecycle_events", True)
            ),
            forward_decision_errors=bool(
                section.get("forward_decision_errors", True)
            ),
            forward_chat_suggestions=bool(
                section.get("forward_chat_suggestions", True)
            ),
            remote_agent_enabled=bool(
                section.get("remote_agent_enabled", True)
            ),
            agent_game_chat_enabled=bool(
                section.get("agent_game_chat_enabled", True)
            ),
            inject_duel_summary=bool(
                section.get("inject_duel_summary", True)
            ),
            allow_agent_deck_edit=bool(
                section.get("allow_agent_deck_edit", False)
            ),
            auto_connect=bool(section.get("auto_connect", True)),
            instance_name=instance_name,
            heartbeat_interval=heartbeat_interval,
        )

    # 从插件配置或容器环境读取 Link 访问令牌
    def resolve_api_token(self) -> str:
        if self.api_token:
            return self.api_token
        if not self.api_token_env:
            return ""
        return os.environ.get(self.api_token_env, "").strip()


class GalateaLinkBridge:
    # 初始化不导入 Link 和深度学习依赖的远程桥接器
    def __init__(
        self,
        settings: GalateaBridgeSettings,
        notifier: Notifier,
        logger: Any,
        session_factory: Callable[..., aiohttp.ClientSession] | None = None,
        decision_handler: DecisionHandler | None = None,
        game_chat_handler: GameChatHandler | None = None,
        duel_summary_handler: DuelSummaryHandler | None = None,
    ) -> None:
        self.settings = settings
        self._notifier = notifier
        self._logger = logger
        self._session_factory = session_factory or aiohttp.ClientSession
        self._decision_handler = decision_handler
        self._game_chat_handler = game_chat_handler
        self._duel_summary_handler = duel_summary_handler
        self._lock = asyncio.Lock()
        self._session: aiohttp.ClientSession | None = None
        self._event_task: asyncio.Task | None = None
        self._owner_umo: str | None = None
        self._generation = 0
        self._remote_status: dict[str, Any] = {
            "state": "unknown",
            "running": False,
            "runtime": None,
        }
        self._last_error: str | None = None
        self._last_server_error: dict[str, Any] | None = None
        self._last_event_type: str | None = None
        self._decision_tasks: dict[tuple[str, int], asyncio.Task] = {}
        self._game_chat_tasks: set[asyncio.Task] = set()
        self._seen_game_chat_sequences: set[int] = set()
        self._duel_trace: dict[str, Any] | None = None
        self._owner_event: Any | None = None
        self._client_id = str(uuid.uuid4())
        self._heartbeat_task: asyncio.Task | None = None
        self._link_reachable = False
        self._last_heartbeat_at: float | None = None
        self._event_stream_connected = False

    # 启动插件级 Link 心跳且允许服务暂时离线
    async def initialize(self) -> None:
        if not self.settings.enabled or not self.settings.auto_connect:
            return
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(),
                name="galatea-link-heartbeat",
            )

    # 立即探测 Link 并更新桥接连接状态
    async def check_connection(self) -> dict[str, Any]:
        if not self.settings.enabled:
            self._link_reachable = False
            return self.get_status()
        try:
            await self._send_heartbeat("connect")
            self._last_error = None
        except Exception as error:
            self._link_reachable = False
            self._last_error = str(error)
        return self.get_status()

    # 返回远程 Link 最近报告的会话运行状态
    @property
    def is_running(self) -> bool:
        return bool(self._remote_status.get("running", False))

    # 返回当前绑定的 AstrBot 会话标识
    @property
    def owner_umo(self) -> str | None:
        return self._owner_umo

    # 返回启动远程对局时绑定的 AstrBot 事件对象
    @property
    def owner_event(self) -> Any | None:
        return self._owner_event

    # 启动或接管远程 Link 对局并开启事件订阅
    async def start(self, owner_umo: str, owner_event: Any | None = None) -> dict[str, Any]:
        normalized_owner = str(owner_umo).strip()
        if not normalized_owner:
            raise ValueError("AstrBot 会话标识不能为空")
        if not self.settings.enabled:
            raise RuntimeError("Galatea Link 功能尚未在插件配置中启用")
        async with self._lock:
            self._assert_owner(normalized_owner)
            await self._send_heartbeat("connect")
            payload = await self._request("POST", "/api/v1/session/start")
            self._remote_status = dict(payload)
            self._owner_umo = normalized_owner
            if owner_event is not None:
                self._owner_event = owner_event
            self._last_error = None
            if self._event_task is None or self._event_task.done():
                self._generation += 1
                generation = self._generation
                self._event_task = asyncio.create_task(
                    self._consume_events(normalized_owner, generation),
                    name=f"galatea-remote-events-{generation}",
                )
            return self.get_status()

    # 保存一次由 AstrBot 主智能体选择的连接卡组和决策配置
    async def configure_session(
        self,
        payload: Mapping[str, Any],
        requester_umo: str | None = None,
    ) -> dict[str, Any]:
        if requester_umo is not None:
            self._assert_owner(str(requester_umo).strip())
        if self.is_running:
            raise RuntimeError("Link 对局运行中不能修改会话配置")
        result = await self._request(
            "POST",
            "/api/v1/session/configure",
            json=dict(payload),
        )
        return dict(result)

    # 停止远程游戏会话并解除本地消息会话绑定
    async def stop(self, requester_umo: str | None = None) -> bool:
        async with self._lock:
            if requester_umo is not None:
                self._assert_owner(str(requester_umo).strip())
            current_task = asyncio.current_task()
            active_tasks = [
                task
                for task in [*self._decision_tasks.values(), *self._game_chat_tasks]
                if task is not current_task
            ]
            self._decision_tasks.clear()
            self._game_chat_tasks.clear()
            for task in active_tasks:
                if not task.done():
                    task.cancel()
            payload = await self._request("POST", "/api/v1/session/stop")
            stopped = bool(payload.get("stopped", False))
            self._remote_status["running"] = False
            self._remote_status["state"] = "stopped"
            self._owner_umo = None
            self._owner_event = None
            self._generation += 1
            event_task = self._event_task
            self._event_task = None
            self._duel_trace = None
            self._seen_game_chat_sequences.clear()
        await self._cancel_task(event_task)
        await asyncio.gather(
            *(self._cancel_task(task) for task in active_tasks),
            return_exceptions=True,
        )
        return stopped

    # 主动刷新远程 Link 脱敏状态
    async def refresh_status(self) -> dict[str, Any]:
        payload = await self._request("GET", "/api/v1/status")
        self._remote_status = dict(payload)
        return self.get_status()

    # 读取 Link 配置中心的脱敏快照，不要求已经启动对局
    async def get_configuration(self) -> dict[str, Any]:
        payload = await self._request("GET", "/api/v1/configuration")
        return dict(payload)

    # 更新 Link 配置中心的非敏感字段并使用版本检查
    async def update_configuration(
        self,
        patch: Mapping[str, Any],
        requester_umo: str | None = None,
    ) -> dict[str, Any]:
        if requester_umo is not None:
            self._assert_owner(str(requester_umo).strip())
        current = await self.get_configuration()
        return dict(
            await self._request(
                "PATCH",
                "/api/v1/configuration",
                json={
                    "patch": dict(patch),
                    "expected_revision": current.get("revision"),
                },
            )
        )

    # 读取 Link 模型协议 V3 仓库和当前选择
    async def get_models(self) -> dict[str, Any]:
        payload = await self._request("GET", "/api/v1/models")
        return dict(payload)

    # 读取 Link 本地卡组和当前 AstrBot 会话可见卡组
    async def get_decks(self, scope_id: str) -> dict[str, Any]:
        payload = await self._request(
            "POST",
            "/api/v1/decks/query",
            json={"scope_id": str(scope_id)},
        )
        return dict(payload)

    # 将工具箱当前会话的 YDK 副本传入 Link 隔离目录
    async def import_toolbox_deck(
        self,
        *,
        scope_id: str,
        display_name: str,
        original_filename: str,
        ydk_text: str,
    ) -> dict[str, Any]:
        payload = await self._request(
            "POST",
            "/api/v1/decks/import",
            json={
                "scope_id": str(scope_id),
                "display_name": str(display_name),
                "instance_name": self.settings.instance_name,
                "original_filename": str(original_filename),
                "ydk_text": ydk_text,
            },
        )
        return dict(payload)

    # 将 Link 本地卡组复制成当前 AstrBot 会话的可编辑副本
    async def copy_local_deck(
        self,
        *,
        scope_id: str,
        deck_ref: str,
    ) -> dict[str, Any]:
        payload = await self._request(
            "POST",
            "/api/v1/decks/copy-local",
            json={
                "scope_id": str(scope_id),
                "deck_ref": str(deck_ref),
                "instance_name": self.settings.instance_name,
            },
        )
        return dict(payload)

    # 修改当前会话已选中的 AstrBot 临时对战卡组
    async def edit_current_deck(
        self,
        scope_id: str,
        operations: list[Mapping[str, Any]],
    ) -> dict[str, Any]:
        payload = await self._request(
            "PATCH",
            "/api/v1/decks/current",
            json={
                "scope_id": str(scope_id),
                "operations": operations,
            },
        )
        return dict(payload)

    # 读取当前 Link 宏观控制快照供 AstrBot 页面复用
    async def get_controls(self) -> dict[str, Any]:
        payload = await self._request("GET", "/api/v1/controls")
        return dict(payload)

    # 选择下次 Link 会话使用的模型文件
    async def select_model(
        self,
        filename: str,
        requester_umo: str | None = None,
    ) -> dict[str, Any]:
        if requester_umo is not None:
            self._assert_owner(str(requester_umo).strip())
        models = await self.get_models()
        selection = models.get("selection") or {}
        return dict(
            await self._request(
                "PATCH",
                "/api/v1/models/selection",
                json={
                    "filename": str(filename).strip(),
                    "expected_revision": selection.get("revision"),
                },
            )
        )

    # 更新 Core 的确定性或温度采样策略
    async def update_core_policy(
        self,
        requester_umo: str,
        policy_mode: str,
    ) -> dict[str, Any]:
        normalized = str(policy_mode).strip().casefold()
        if normalized not in {"greedy", "deployment"}:
            raise ValueError("Core 策略只能是 greedy 或 deployment")
        controls = await self.update_controls(
            requester_umo,
            {"intervention": {"core_policy_mode": normalized}},
        )
        return dict(controls.get("intervention") or {})

    # 更新 Core Deployment 策略的动作温度
    async def update_core_temperature(
        self,
        requester_umo: str,
        temperature: float,
    ) -> dict[str, Any]:
        normalized = float(temperature)
        if not 0.05 <= normalized <= 5.0:
            raise ValueError("Core 模型温度必须位于 0.05 到 5.0")
        controls = await self.update_controls(
            requester_umo,
            {"intervention": {"core_temperature": normalized}},
        )
        return dict(controls.get("intervention") or {})

    # 读取能力声明便于 AstrBot Pages 判断可用功能
    async def get_capabilities(self) -> dict[str, Any]:
        payload = await self._request("GET", "/api/v1/capabilities")
        return dict(payload)

    # 读取当前对局最近一次 LLM 可见观察
    async def get_latest_observation(self, requester_umo: str) -> dict[str, Any] | None:
        self._require_owner(requester_umo)
        payload = await self._request("GET", "/api/v1/observation")
        return dict(payload) if isinstance(payload, Mapping) else payload

    # 读取当前等待 AstrBot 主智能体处理的决策请求
    async def get_pending_decision(self, requester_umo: str) -> dict[str, Any] | None:
        self._require_owner(requester_umo)
        payload = await self._request("GET", "/api/v1/decisions/pending")
        return dict(payload) if isinstance(payload, Mapping) else payload

    # 提交 AstrBot 主智能体选择的当前合法动作
    async def submit_remote_decision(
        self,
        requester_umo: str,
        request_id: int,
        *,
        session_id: str,
        observation_id: int | None,
        choice_id: int,
        reason: str = "",
        chat_message: str | None = None,
        intervention_update: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._require_owner(requester_umo)
        return dict(
            await self._request(
                "POST",
                f"/api/v1/decisions/{int(request_id)}",
                json={
                    "session_id": session_id,
                    "observation_id": observation_id,
                    "choice_id": int(choice_id),
                    "reason": reason,
                    "chat_message": chat_message,
                    "intervention_update": dict(intervention_update)
                    if intervention_update is not None
                    else None,
                },
            )
        )

    # 将 QQ 等社交平台消息异步投递到 Link 事件流
    async def publish_external_message(
        self,
        requester_umo: str,
        text: str,
        *,
        sender_id: str | None = None,
    ) -> dict[str, Any]:
        self._require_owner(requester_umo)
        return dict(
            await self._request(
                "POST",
                "/api/v1/external-message",
                json={
                    "text": str(text),
                    "source": "astrbot.qq",
                    "sender_id": sender_id,
                },
            )
        )

    # 使用当前控制版本提交统一宏观控制补丁
    async def update_controls(
        self,
        requester_umo: str,
        patch: Mapping[str, Any],
    ) -> dict[str, Any]:
        self._assert_owner(str(requester_umo).strip())
        controls = await self._request("GET", "/api/v1/controls")
        updated = await self._request(
            "PATCH",
            "/api/v1/controls",
            json={
                "patch": dict(patch),
                "expected_revision": controls.get("revision"),
            },
        )
        return dict(updated)

    # 返回不含访问令牌的桥接状态缓存
    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self.settings.enabled,
            "running": self.is_running,
            "owner_umo": self._owner_umo,
            "base_url": self.settings.base_url,
            "last_event_type": self._last_event_type,
            "last_error": self._last_error,
            "last_server_error": (
                dict(self._last_server_error)
                if self._last_server_error is not None
                else None
            ),
            "connection_state": (
                "disabled"
                if not self.settings.enabled
                else "connected"
                if self._link_reachable
                else "unreachable"
            ),
            "link_reachable": self._link_reachable,
            "event_stream_connected": self._event_stream_connected,
            "last_heartbeat_at": self._last_heartbeat_at,
            "client_id": self._client_id,
            "instance_name": self.settings.instance_name,
            "remote_agent_enabled": self.settings.remote_agent_enabled,
            "agent_game_chat_enabled": self.settings.agent_game_chat_enabled,
            "inject_duel_summary": self.settings.inject_duel_summary,
            "allow_agent_deck_edit": self.settings.allow_agent_deck_edit,
            "active_remote_decisions": sum(
                1 for task in self._decision_tasks.values() if not task.done()
            ),
            "runtime": self._remote_status.get("runtime"),
        }

    # 更新远程对局的 LLM 介入模式
    async def update_mode(self, requester_umo: str, mode: str) -> dict[str, Any]:
        normalized_mode = str(mode).strip().lower()
        if normalized_mode not in VALID_INTERVENTION_MODES:
            choices = ", ".join(sorted(VALID_INTERVENTION_MODES))
            raise ValueError(f"不支持的介入模式，可选值为 {choices}")
        self._require_owner(requester_umo)
        controls = await self._request("GET", "/api/v1/controls")
        updated = await self._request(
            "PATCH",
            "/api/v1/controls",
            json={
                "patch": {"intervention": {"mode": normalized_mode}},
                "expected_revision": controls.get("revision"),
            },
        )
        return dict(updated["intervention"])

    # 更新远程对局的 Core 置信度阈值
    async def update_threshold(
        self,
        requester_umo: str,
        threshold: float,
    ) -> dict[str, Any]:
        normalized_threshold = float(threshold)
        if not 0.0 <= normalized_threshold <= 1.0:
            raise ValueError("Core 置信度阈值必须位于 0 到 1")
        self._require_owner(requester_umo)
        controls = await self._request("GET", "/api/v1/controls")
        updated = await self._request(
            "PATCH",
            "/api/v1/controls",
            json={
                "patch": {
                    "intervention": {
                        "core_confidence_threshold": normalized_threshold
                    }
                },
                "expected_revision": controls.get("revision"),
            },
        )
        return dict(updated["intervention"])

    # 将 AstrBot 文本发送到远程游戏内聊天接口
    async def send_game_chat(self, requester_umo: str, text: str) -> dict[str, Any]:
        self._require_owner(requester_umo)
        return await self._request(
            "POST",
            "/api/v1/chat",
            json={"text": str(text)},
        )

    # 异步读取远程 Link 的最近游戏聊天记录
    async def get_game_chat_history(
        self,
        requester_umo: str,
        max_messages: int = 12,
    ) -> list[dict[str, Any]]:
        self._require_owner(requester_umo)
        payload = await self._request(
            "GET",
            f"/api/v1/chat/history?limit={int(max_messages)}",
        )
        return list(payload)

    # 关闭插件自身网络资源且不终止独立 Link 服务
    async def terminate(self) -> None:
        self._generation += 1
        await self._cancel_task(self._heartbeat_task)
        self._heartbeat_task = None
        await self._cancel_task(self._event_task)
        self._event_task = None
        self._owner_event = None
        decision_tasks = list(self._decision_tasks.values())
        self._decision_tasks.clear()
        game_chat_tasks = list(self._game_chat_tasks)
        self._game_chat_tasks.clear()
        await asyncio.gather(
            *(
                self._cancel_task(task)
                for task in [*decision_tasks, *game_chat_tasks]
            ),
            return_exceptions=True,
        )
        if self.settings.enabled and self._link_reachable:
            try:
                await self._send_heartbeat("disconnect")
            except Exception:
                pass
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    # 创建或复用插件级 HTTP 客户端
    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.settings.request_timeout)
            self._session = self._session_factory(timeout=timeout)
        return self._session

    # 构造带可选 Bearer 令牌的请求头
    def _headers(self) -> dict[str, str]:
        token = self.settings.resolve_api_token()
        return {"Authorization": f"Bearer {token}"} if token else {}

    # 执行 Link JSON API 请求并展开统一响应格式
    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        session = await self._get_session()
        url = f"{self.settings.base_url}{path}"
        headers = dict(kwargs.pop("headers", {}))
        headers.update(self._headers())
        try:
            async with session.request(method, url, headers=headers, **kwargs) as response:
                payload = await response.json(content_type=None)
                if response.status >= 400:
                    detail = payload.get("error", {}) if isinstance(payload, Mapping) else {}
                    message = detail.get("message") or f"HTTP {response.status}"
                    raise RuntimeError(f"Galatea Link 请求失败: {message}")
                if not isinstance(payload, Mapping) or "data" not in payload:
                    raise RuntimeError("Galatea Link 返回了无效响应结构")
                return payload["data"]
        except asyncio.TimeoutError as error:
            raise RuntimeError("Galatea Link 请求超时") from error
        except aiohttp.ClientError as error:
            raise RuntimeError(f"无法连接 Galatea Link: {error}") from error

    # 定时续租 Link 侧的 AstrBot 集成状态
    async def _heartbeat_loop(self) -> None:
        while self.settings.enabled and self.settings.auto_connect:
            try:
                await self._send_heartbeat("heartbeat")
                self._last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as error:
                was_reachable = self._link_reachable
                self._link_reachable = False
                self._last_error = str(error)
                if was_reachable:
                    self._logger.error(f"Galatea Link 连接已断开: {error}")
            await asyncio.sleep(self.settings.heartbeat_interval)

    # 向 Link 登记当前插件实例且不包含平台消息或密钥
    async def _send_heartbeat(self, action: str) -> dict[str, Any]:
        was_reachable = self._link_reachable
        result = await self._request(
            "POST",
            "/api/v1/integrations/astrbot/heartbeat",
            json={
                "client_id": self._client_id,
                "instance_name": self.settings.instance_name,
                "plugin_version": "1.10.5",
                "remote_agent_enabled": self.settings.remote_agent_enabled,
                "agent_game_chat_enabled": self.settings.agent_game_chat_enabled,
                "allow_agent_deck_edit": self.settings.allow_agent_deck_edit,
                "action": action,
            },
        )
        self._link_reachable = action != "disconnect"
        self._last_heartbeat_at = time.time()
        if self._link_reachable and not was_reachable:
            info = getattr(self._logger, "info", None)
            if callable(info):
                info(
                    "Galatea Link 已连接 "
                    f"instance={self.settings.instance_name} "
                    f"url={self.settings.base_url}"
                )
        link_status = result.get("link") if isinstance(result, Mapping) else None
        if isinstance(link_status, Mapping):
            self._remote_status.update(link_status)
        return dict(result)

    # 持续消费远程事件并在意外断线后自动重连
    async def _consume_events(self, owner_umo: str, generation: int) -> None:
        while generation == self._generation:
            try:
                session = await self._get_session()
                websocket_url = (
                    f"{self.settings.base_url}/api/v1/events"
                    .replace("http://", "ws://", 1)
                    .replace("https://", "wss://", 1)
                )
                async with session.ws_connect(
                    websocket_url,
                    headers=self._headers(),
                    heartbeat=30.0,
                ) as websocket:
                    self._event_stream_connected = True
                    async for message in websocket:
                        if generation != self._generation:
                            return
                        if message.type != aiohttp.WSMsgType.TEXT:
                            continue
                        payload = message.json()
                        event = payload.get("event", {})
                        if isinstance(event, Mapping):
                            await self._forward_event(owner_umo, event)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._last_error = str(error)
                self._logger.error(f"Galatea Link 事件连接异常: {error}")
            finally:
                self._event_stream_connected = False
            if generation == self._generation:
                await asyncio.sleep(self.settings.reconnect_delay)

    # 按插件通知策略筛选并格式化 Link 事件
    async def _forward_event(self, owner_umo: str, event: Mapping[str, Any]) -> None:
        event_type = str(event.get("event_type", ""))
        payload = event.get("payload", {})
        if not isinstance(payload, Mapping):
            payload = {}
        self._last_event_type = event_type
        if event_type == "service.connected":
            if isinstance(payload, Mapping):
                self._remote_status = dict(payload)
                runtime = payload.get("runtime")
                if (
                    isinstance(runtime, Mapping)
                    and runtime.get("duel_active")
                    and self._duel_trace is None
                ):
                    self._update_duel_trace("duel.started", {})
            return
        if event_type == "agent.decision.requested":
            if self._decision_handler is not None:
                key = self._decision_key(payload)
                current = self._decision_tasks.get(key)
                if current is not None and not current.done():
                    return
                for stale_key, stale_task in list(self._decision_tasks.items()):
                    if stale_key == key:
                        continue
                    self._decision_tasks.pop(stale_key, None)
                    if not stale_task.done():
                        stale_task.cancel()
                task = asyncio.create_task(
                    self._dispatch_decision(owner_umo, dict(payload)),
                    name=f"galatea-remote-decision-{payload.get('request_id')}",
                )
                self._decision_tasks[key] = task
                task.add_done_callback(
                    lambda completed, decision_key=key: self._discard_decision_task(
                        decision_key,
                        completed,
                    )
                )
            return
        if event_type == "agent.decision.closed":
            task = self._decision_tasks.pop(self._decision_key(payload), None)
            if task is not None and task is not asyncio.current_task() and not task.done():
                task.cancel()
            return
        if event_type == "game_chat.received" and (
            payload.get("echo_of_sequence") is not None
            or not self._mark_game_chat_sequence(payload.get("sequence"))
        ):
            return
        if event_type == "room.joined":
            self._last_server_error = None
        elif event_type == "server.error":
            self._last_server_error = dict(payload)
        self._update_duel_trace(event_type, payload)
        if event_type in {
            "service.session.ended",
            "service.session.stopped",
            "service.session.failed",
        }:
            self._remote_status["running"] = False
            self._remote_status["state"] = "failed" if event_type.endswith("failed") else "stopped"
            self._cancel_agent_tasks()
        if event_type == "game_chat.received":
            role_name = {
                "opponent": "对手",
                "spectator": "观战者",
                "system": "系统",
                "agent": "Galatea",
            }.get(str(payload.get("role", "")), "玩家")
            text = str(payload.get("text", "")).strip()
            if text and self.settings.forward_game_chat:
                await self._notify(owner_umo, f"💬 [游戏内·{role_name}] {text}")
            if (
                text
                and str(payload.get("role", "")) == "opponent"
                and self.settings.remote_agent_enabled
                and self.settings.agent_game_chat_enabled
                and self._game_chat_handler is not None
            ):
                task = asyncio.create_task(
                    self._dispatch_game_chat(owner_umo, dict(payload)),
                    name=f"galatea-game-chat-{payload.get('sequence', 'unknown')}",
                )
                self._game_chat_tasks.add(task)
                task.add_done_callback(self._game_chat_tasks.discard)
            return
        if event_type == "chat.suggested" and self.settings.forward_chat_suggestions:
            text = str(payload.get("message", "")).strip()
            if text:
                await self._notify(owner_umo, f"💭 [LLM 发言建议] {text}")
            return
        if (
            event_type == "connection.protocol_version_rejected"
            and self.settings.forward_lifecycle_events
        ):
            active = int(payload.get("active_version", 0))
            required = int(payload.get("required_version", 0))
            await self._notify(
                owner_umo,
                f"⚠️ 游戏协议版本被拒 当前 0x{active:X} 服务端要求 0x{required:X}",
            )
            return
        if (
            event_type == "connection.protocol_version_retrying"
            and self.settings.forward_lifecycle_events
        ):
            required = int(payload.get("required_version", 0))
            retry = int(payload.get("retry", 0))
            maximum = int(payload.get("max_retries", 0))
            await self._notify(
                owner_umo,
                f"🔁 正在使用协议 0x{required:X} 自动重连 {retry}/{maximum}",
            )
            return
        lifecycle_messages = {
            "connection.connected": "🔗 Galatea Link 已连接游戏服务器",
            "connection.failed": "❌ Galatea Link 连接游戏服务器失败",
            "room.joined": "🚪 Galatea 已加入决斗房间",
            "duel.started": "⚔️ Galatea 对局已经开始",
            "link.closed": "⏹️ Galatea Link 连接已经关闭",
        }
        if self.settings.forward_lifecycle_events and event_type == "duel.result":
            await self._notify(owner_umo, self._format_duel_result_notice(payload))
        if (
            self.settings.forward_lifecycle_events
            and event_type == "duel.ended"
            and self._duel_trace is not None
        ):
            await self._notify(owner_umo, self._format_duel_result_notice(payload))
        if self.settings.forward_lifecycle_events and event_type in lifecycle_messages:
            await self._notify(owner_umo, lifecycle_messages[event_type])
        summary_terminal_events = {
            "duel.result",
            "duel.ended",
            "link.closed",
            "service.session.ended",
            "service.session.stopped",
            "service.session.failed",
        }
        if event_type in summary_terminal_events:
            summary = self._finish_duel_trace(payload, event_type=event_type)
            if summary is not None and self._duel_summary_handler is not None:
                try:
                    await self._duel_summary_handler(owner_umo, summary)
                except Exception as error:
                    self._logger.error(f"AstrBot 对局摘要保存失败: {error}")
            if event_type in {"duel.result", "duel.ended"}:
                return
        error_events = {
            "core.timed_out": "Core 本地推理超时，本局已切换安全回退",
            "decision.preprocessing.timed_out": "复杂动作预处理超时，已切换 RuleBot",
            "decision.preprocessing.failed": "复杂动作预处理失败，已切换 RuleBot",
            "llm.failed": "LLM 决策失败",
            "llm.timed_out": "LLM 决策超时",
            "decision.failed": "动作决策失败",
            "server.error": "游戏服务器返回错误",
            "message.processing_failed": "游戏消息处理失败",
            "game_chat.decode_failed": "游戏聊天解析失败",
            "game_chat.auto_send_failed": "LLM 游戏聊天发送失败",
            "runtime.controls.failed": "运行时控制更新失败",
            "service.session.failed": "Link 远程会话失败",
        }
        if self.settings.forward_decision_errors and event_type in error_events:
            detail = payload.get("error") or payload.get("reason")
            suffix = f": {detail}" if detail else ""
            await self._notify(owner_umo, f"⚠️ {error_events[event_type]}{suffix}")

    # 发送通知并隔离消息平台异常
    async def _notify(self, owner_umo: str, text: str) -> None:
        try:
            await self._notifier(owner_umo, text)
        except Exception as error:
            self._logger.error(f"Galatea AstrBot 通知发送失败: {error}")

    # 将远程决策请求交给 AstrBot 主智能体并隔离处理异常
    async def _dispatch_decision(
        self,
        owner_umo: str,
        payload: Mapping[str, Any],
    ) -> None:
        try:
            remaining = self._remaining_decision_budget(payload)
            if remaining <= 0:
                return
            await asyncio.wait_for(
                self._decision_handler(owner_umo, payload),
                timeout=remaining,
            )
        except asyncio.TimeoutError:
            warning = getattr(self._logger, "warning", self._logger.error)
            warning(
                "AstrBot 远程决策已到期并取消: "
                f"request_id={payload.get('request_id')}"
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._last_error = str(error)
            self._logger.error(f"AstrBot 远程决策处理失败: {error}")

    # 生成跨事件唯一的远程决策任务键
    @staticmethod
    def _decision_key(payload: Mapping[str, Any]) -> tuple[str, int]:
        try:
            request_id = int(payload.get("request_id", -1))
        except (TypeError, ValueError):
            request_id = -1
        return str(payload.get("session_id", "")), request_id

    # 计算远程决策剩余预算并预留提交响应时间
    @staticmethod
    def _remaining_decision_budget(payload: Mapping[str, Any]) -> float:
        try:
            expires_at = float(payload.get("expires_at"))
        except (TypeError, ValueError):
            try:
                budget = float(payload.get("budget_seconds", 15.0))
            except (TypeError, ValueError):
                budget = 15.0
            expires_at = time.time() + max(0.0, budget)
        return max(0.0, expires_at - time.time() - 0.25)

    # 仅在回调仍对应同一任务时移除远程决策记录
    def _discard_decision_task(
        self,
        key: tuple[str, int],
        task: asyncio.Task,
    ) -> None:
        if self._decision_tasks.get(key) is task:
            self._decision_tasks.pop(key, None)

    # 取消会话结束后不应继续运行的智能体任务
    def _cancel_agent_tasks(self) -> None:
        current_task = asyncio.current_task()
        tasks = [*self._decision_tasks.values(), *self._game_chat_tasks]
        self._decision_tasks.clear()
        self._game_chat_tasks.clear()
        for task in tasks:
            if task is not current_task and not task.done():
                task.cancel()

    # 将单条去重后的对手聊天交给 AstrBot 主智能体
    async def _dispatch_game_chat(
        self,
        owner_umo: str,
        payload: Mapping[str, Any],
    ) -> None:
        try:
            await self._game_chat_handler(owner_umo, payload)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._last_error = str(error)
            self._logger.error(f"AstrBot 游戏聊天处理失败: {error}")

    # 记录聊天序号并限制去重缓存容量
    def _mark_game_chat_sequence(self, raw_sequence: Any) -> bool:
        try:
            sequence = int(raw_sequence)
        except (TypeError, ValueError):
            return True
        if sequence in self._seen_game_chat_sequences:
            return False
        self._seen_game_chat_sequences.add(sequence)
        if len(self._seen_game_chat_sequences) > 512:
            newest = sorted(self._seen_game_chat_sequences)[-256:]
            self._seen_game_chat_sequences = set(newest)
        return True

    # 从事件流累计无需额外 LLM 的低开销对局摘要数据
    def _update_duel_trace(
        self,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> None:
        if event_type == "duel.started":
            self._seen_game_chat_sequences.clear()
            self._duel_trace = {
                "started_at": time.time(),
                "decision_count": 0,
                "decision_sources": {},
                "incoming_chat_count": 0,
                "outgoing_chat_count": 0,
                "last_turn": None,
                "last_phase": None,
            }
            return
        trace = self._duel_trace
        if trace is None:
            return
        if event_type == "decision.committed":
            trace["decision_count"] += 1
            source = str(payload.get("source") or "unknown")
            sources = trace["decision_sources"]
            sources[source] = int(sources.get(source, 0)) + 1
        elif event_type == "game_chat.received" and payload.get("echo_of_sequence") is None:
            trace["incoming_chat_count"] += 1
        elif event_type == "game_chat.sent":
            trace["outgoing_chat_count"] += 1
        elif event_type == "observation.updated":
            turn = payload.get("turn")
            if isinstance(turn, Mapping):
                trace["last_turn"] = turn.get("number")
                trace["last_phase"] = turn.get("phase_name")
        elif event_type in {"duel.result", "duel.ended"}:
            result_keys = {
                "outcome",
                "winner_role",
                "winner_core_player_id",
                "self_core_player_id",
                "reason_code",
                "reason",
                "termination",
            }
            if any(key in payload for key in result_keys):
                trace["result"] = {
                    key: payload.get(key)
                    for key in result_keys
                }

    # 完成并清空当前低开销对局摘要
    def _finish_duel_trace(
        self,
        payload: Mapping[str, Any],
        *,
        event_type: str = "duel.ended",
    ) -> dict[str, Any] | None:
        trace = self._duel_trace
        self._duel_trace = None
        if trace is None:
            return None
        ended_at = time.time()
        result = trace.pop("result", None)
        if not isinstance(result, Mapping):
            fallback_reasons = {
                "link.closed": "Link 连接关闭",
                "service.session.ended": "Link 会话结束",
                "service.session.stopped": "Link 会话被主动停止",
                "service.session.failed": "Link 会话异常结束",
            }
            result = {
                "outcome": "unknown",
                "winner_role": "unknown",
                "reason_code": None,
                "reason": fallback_reasons.get(event_type, "未收到胜负消息"),
                "termination": event_type,
            }
        return {
            "schema_version": "galatea.astrbot.duel_summary.v1",
            **trace,
            "result": dict(result),
            "ended_at": ended_at,
            "duration_seconds": max(0, round(ended_at - trace["started_at"])),
            "server_message_type": payload.get("server_message_type"),
        }

    # 将结构化胜负结果转换为游戏会话通知
    @staticmethod
    def _format_duel_result_notice(payload: Mapping[str, Any]) -> str:
        outcome_names = {
            "self_win": "Galatea 胜利",
            "opponent_win": "对手胜利",
            "draw": "平局",
            "unknown": "胜负未知",
        }
        outcome = outcome_names.get(str(payload.get("outcome")), "胜负未知")
        reason = str(payload.get("reason") or "未收到结束原因")
        return f"🏁 Galatea 对局已经结束：{outcome}（{reason}）"

    # 校验调用者是否拥有当前插件会话绑定
    def _assert_owner(self, requester_umo: str) -> None:
        if self._owner_umo is not None and requester_umo != self._owner_umo:
            raise PermissionError("当前 Galatea 对局已绑定到其他 AstrBot 会话")

    # 校验活动会话归属并拒绝未启动控制
    def _require_owner(self, requester_umo: str) -> None:
        if self._owner_umo is None:
            raise RuntimeError("AstrBot 尚未绑定 Galatea Link 对局")
        self._assert_owner(str(requester_umo).strip())

    # 取消后台任务并吸收关闭异常
    @staticmethod
    async def _cancel_task(task: asyncio.Task | None) -> None:
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
