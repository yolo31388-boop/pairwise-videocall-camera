"""视频通话：摄像头切换、画中画、码率恢复、音频路由、画面比例与设备回调。

本模块用纯 Python 数据模型表达通话状态，不依赖任何平台 SDK。时间统一以毫秒
显式给出，所有算法都是确定性的，便于重放（replay）与审计（audit）。

六个核心函数与线上问题的对应关系：

* ``vcl_preopen_lens``   切换摄像头时先预打开目标镜头，首帧就绪后再原子切换，
  旧镜头在重叠窗口内继续出帧——不黑屏，对方也不会停在上一帧。
* ``vcl_pip_render``     画中画渲染不受 UI 生命周期影响，后台仍按帧到达驱动。
* ``vcl_bitrate_recover``码率不只会降：探测良好时按吞吐回升，拥塞时乘性下降。
* ``vcl_audio_route``    设备插拔回调后按优先级重新选路并重新申请音频焦点。
* ``vcl_aspect_fit``     本地预览裁切填充、远端等比 contain，绝不非等比拉伸。
* ``vcl_device_callback``把设备/生命周期/网络事件统一分派给上述能力。
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Mapping

__all__ = [
    "CallConfig", "LensState", "LensManager", "NetworkState", "PipState",
    "AudioState", "VCallState", "vcl_preopen_lens", "vcl_pip_render",
    "vcl_bitrate_recover", "vcl_audio_route", "vcl_aspect_fit",
    "vcl_device_callback", "load_vcall", "build_vcall", "render_vcall",
    "validate_vcall", "metrics_vcall", "audit_vcall", "fallback_vcall",
    "determinism_vcall", "replay_vcall",
]

FRAME_INTERVAL_MS = 33
SWITCH_OVERLAP_MS = 250          # 新旧镜头同时出帧的重叠窗口
PIP_BACKGROUND_OK = True
BITRATE_MIN_KBPS = 100
BITRATE_MAX_KBPS = 3000
BITRATE_START_KBPS = 1200
BITRATE_DECREASE_FACTOR = 0.7    # 拥塞时乘性下降
BITRATE_INCREASE_FACTOR = 1.25   # 良好探测时回升
BITRATE_TO_HEADROOM = 0.80       # 码率目标 = 探测吞吐的 80%
AUDIO_PRIORITY = ("bluetooth", "headset", "speaker")
FACINGS = ("front", "back")

@dataclass
class LensState:
    """单个摄像头镜头的生命周期状态。"""

    facing: str
    status: str = "closed"        # closed | opening | open
    open_started_ms: int | None = None
    first_frame_ms: int | None = None
    frame_count: int = 0
    last_frame_ms: int | None = None

    def is_ready(self) -> bool:
        return self.status == "open" and self.first_frame_ms is not None


@dataclass
class LensManager:
    """前后镜头管理器：预打开目标镜头，首帧就绪后原子切换。"""

    lenses: dict[str, LensState] = field(default_factory=dict)
    active: str = "front"
    pending: str | None = None
    switch_started_ms: int | None = None
    switch_committed_ms: int | None = None
    overlap_until_ms: int | None = None
    switch_count: int = 0
    black_frame_count: int = 0

    def __post_init__(self) -> None:
        for facing in FACINGS:
            self.lenses.setdefault(facing, LensState(facing=facing))
        self.lenses[self.active].status = "open"
        self.lenses[self.active].first_frame_ms = 0

    # -- 内部 --------------------------------------------------------------
    def _other(self, facing: str) -> str:
        return "back" if facing == "front" else "front"

    def _emit(self, facing: str, now_ms: int) -> bool:
        lens = self.lenses[facing]
        if not lens.is_ready():
            return False
        lens.frame_count += 1
        lens.last_frame_ms = now_ms
        return True

    # -- 对外 --------------------------------------------------------------
    def request_switch(self, facing: str | None, now_ms: int) -> dict[str, Any]:
        """请求切到 ``facing``；立即开始预打开，不阻塞当前镜头出帧。"""
        target = facing or self._other(self.active)
        if target not in FACINGS:
            raise ValueError(f"unknown facing: {target!r}")
        if self.pending == target or self.active == target:
            return {"target": target, "committed": False, "reason": "already-active-or-pending"}
        lens = self.lenses[target]
        if not lens.is_ready():
            lens.status = "opening"
            lens.open_started_ms = now_ms
            # 冷启动代价模型：首帧约 120ms 后到达（确定性）
            lens.first_frame_ms = now_ms + 120
        self.pending = target
        self.switch_started_ms = now_ms
        self.switch_committed_ms = self.lenses[target].first_frame_ms
        self.overlap_until_ms = (self.switch_committed_ms or now_ms) + SWITCH_OVERLAP_MS
        self.switch_count += 1
        return {
            "target": target,
            "committed": False,
            "preopen_started_ms": now_ms,
            "expected_first_frame_ms": self.switch_committed_ms,
        }

    def tick(self, now_ms: int, frames_per_tick: int = 1) -> dict[str, Any]:
        """推进一帧时间：先产出帧，再在首帧就绪时提交切换。"""
        emitted: list[str] = []
        # 提交条件：pending 镜头首帧已经产出
        if self.pending is not None:
            target = self.pending
            t = self.lenses[target]
            if t.first_frame_ms is not None and now_ms >= t.first_frame_ms:
                t.status = "open"
                self.active = target
                self.pending = None
                self.switch_committed_ms = now_ms
                self.overlap_until_ms = now_ms + SWITCH_OVERLAP_MS
        # 出帧：活动镜头，以及重叠窗口内仍在线的旧镜头
        for facing in FACINGS:
            lens = self.lenses[facing]
            if not lens.is_ready():
                continue
            in_overlap = self.overlap_until_ms is not None and now_ms <= self.overlap_until_ms
            if facing == self.active or (in_overlap and lens.last_frame_ms is not None):
                for _ in range(frames_per_tick):
                    if self._emit(facing, now_ms):
                        emitted.append(facing)
        if not emitted:
            self.black_frame_count += 1
        return {
            "t_ms": now_ms,
            "active": self.active,
            "pending": self.pending,
            "emitted": emitted,
            "black": not emitted,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "pending": self.pending,
            "switch_committed_ms": self.switch_committed_ms,
            "switch_count": self.switch_count,
            "black_frame_count": self.black_frame_count,
            "lenses": {k: asdict(v) for k, v in self.lenses.items()},
        }


@dataclass
class NetworkState:
    """网络与码率状态。"""

    estimate_throughput_kbps: float = 1500.0
    target_bitrate_kbps: float = float(BITRATE_START_KBPS)
    congestion: bool = False
    samples: list[dict[str, Any]] = field(default_factory=list)

    def apply_probe(self, throughput_kbps: float, loss_ratio: float = 0.0,
                    now_ms: int | None = None) -> dict[str, Any]:
        prev = self.target_bitrate_kbps
        self.estimate_throughput_kbps = float(throughput_kbps)
        self.congestion = loss_ratio >= 0.10 or throughput_kbps < BITRATE_MIN_KBPS * 1.5
        if self.congestion:
            # 乘性下降：每次拥塞探测下调 30%，避免断崖式降质
            target = prev * BITRATE_DECREASE_FACTOR
        else:
            # 回升：探测吞吐的 80% 与上次码率的乘性上探取较大者
            headroom = float(throughput_kbps) * BITRATE_TO_HEADROOM
            target = max(headroom, prev * BITRATE_INCREASE_FACTOR)
        target = min(float(BITRATE_MAX_KBPS), max(float(BITRATE_MIN_KBPS), target))
        self.target_bitrate_kbps = target
        sample = {
            "t_ms": now_ms,
            "throughput_kbps": float(throughput_kbps),
            "loss_ratio": float(loss_ratio),
            "congestion": self.congestion,
            "prev_kbps": prev,
            "target_kbps": target,
            "direction": "down" if target < prev else ("up" if target > prev else "hold"),
        }
        self.samples.append(sample)
        return sample


@dataclass
class PipState:
    """画中画窗口状态。"""

    enabled: bool = False
    app_in_foreground: bool = True
    frames_rendered: int = 0
    stale_since_ms: int | None = None
    last_render_ms: int | None = None
    paused_by_ui_lifecycle: bool = False

    def set_foreground(self, foreground: bool, now_ms: int) -> None:
        self.app_in_foreground = bool(foreground)
        # 关键：进入后台时不暂停渲染，只要 PIP 开着就继续
        self.paused_by_ui_lifecycle = False

    def on_frame(self, now_ms: int, has_content: bool = True) -> bool:
        """帧到达即渲染；后台/前台一视同仁。"""
        if not self.enabled:
            return False
        if not has_content:
            if self.stale_since_ms is None:
                self.stale_since_ms = now_ms
            return False
        self.frames_rendered += 1
        self.last_render_ms = now_ms
        self.stale_since_ms = None
        return True

    def is_stale(self, now_ms: int, threshold_ms: int = 500) -> bool:
        if not self.enabled:
            return False
        anchor = self.last_render_ms if self.last_render_ms is not None else self.stale_since_ms
        return anchor is not None and now_ms - anchor > threshold_ms


@dataclass
class AudioState:
    """音频设备与路由状态。"""

    available: set[str] = field(default_factory=lambda: {"speaker"})
    route: str = "speaker"
    bluetooth_sco: bool = False
    route_changes: int = 0
    focus_requests: int = 0

    def on_device_event(self, device_type: str, connected: bool) -> str:
        """插拔回调：更新可用设备集合并按优先级重选路由。"""
        if device_type in ("bluetooth", "headset"):
            if connected:
                self.available.add(device_type)
            else:
                self.available.discard(device_type)
        elif device_type == "speaker":
            pass
        new_route = self._pick()
        if new_route != self.route:
            self.route = new_route
            self.route_changes += 1
            self.focus_requests += 1
        self.bluetooth_sco = self.route == "bluetooth"
        return self.route

    def _pick(self) -> str:
        for dev in AUDIO_PRIORITY:
            if dev in self.available:
                return dev
        return "speaker"


@dataclass
class VCallState:
    """一次通话的完整状态，可序列化、可重放、可审计。"""

    session_id: str = "vcall"
    lens: LensManager = field(default_factory=LensManager)
    network: NetworkState = field(default_factory=NetworkState)
    pip: PipState = field(default_factory=PipState)
    audio: AudioState = field(default_factory=AudioState)
    orientation: int = 0                 # 0/90/180/270
    source_size: tuple[int, int] = (1280, 720)
    viewport_size: tuple[int, int] = (1080, 1920)
    local_mode: str = "cover"
    remote_mode: str = "contain"
    events: list[dict[str, Any]] = field(default_factory=list)

    def record(self, event_kind: str, now_ms: int | None, **payload: Any) -> None:
        self.events.append({"kind": event_kind, "t_ms": now_ms, **payload})

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "lens": self.lens.to_dict(),
            "network": {
                "estimate_throughput_kbps": self.network.estimate_throughput_kbps,
                "target_bitrate_kbps": self.network.target_bitrate_kbps,
                "congestion": self.network.congestion,
                "samples": copy.deepcopy(self.network.samples),
            },
            "pip": asdict(self.pip),
            "audio": {
                "available": sorted(self.audio.available),
                "route": self.audio.route,
                "bluetooth_sco": self.audio.bluetooth_sco,
                "route_changes": self.audio.route_changes,
                "focus_requests": self.audio.focus_requests,
            },
            "video": {
                "orientation": self.orientation,
                "source_size": list(self.source_size),
                "viewport_size": list(self.viewport_size),
                "local_mode": self.local_mode,
                "remote_mode": self.remote_mode,
            },
            "events": copy.deepcopy(self.events),
        }


@dataclass
class CallConfig:
    """建立通话时的配置。"""

    session_id: str = "vcall"
    start_facing: str = "front"
    source_size: tuple[int, int] = (1280, 720)
    viewport_size: tuple[int, int] = (1080, 1920)
    orientation: int = 0
    pip_enabled: bool = False
    start_bitrate_kbps: int = BITRATE_START_KBPS


def _coerce_state(obj: Any) -> VCallState:
    """把任意入口参数归一化成 VCallState，保证每个函数对 (1,) 也可用。"""
    if isinstance(obj, VCallState):
        return obj
    if isinstance(obj, LensManager):
        state = VCallState()
        state.lens = obj
        return state
    if isinstance(obj, Mapping):
        return load_vcall(obj)
    return build_vcall(CallConfig())


def _round_rect(x: float, y: float, w: float, h: float) -> dict[str, float]:
    return {"x": round(x, 3), "y": round(y, 3), "w": round(w, 3), "h": round(h, 3)}


def vcl_preopen_lens(state: Any, facing: str | None = None, now_ms: int = 0) -> dict[str, Any]:
    """切换摄像头：预打开目标镜头，首帧就绪后原子切换，重叠窗口内双路出帧。"""
    st = _coerce_state(state)
    req = st.lens.request_switch(facing, now_ms)
    st.record("lens.preopen", now_ms, **req)
    return {
        "switch": req,
        "active_before": st.lens.active,
        "lens": st.lens.to_dict(),
        # 黑屏帧数必须为 0：旧镜头在切换提交前一直在出帧
        "black_frame_count": st.lens.black_frame_count,
    }


def vcl_pip_render(state: Any, enabled: bool = True, foreground: bool = True,
                   now_ms: int = 0, frame_present: bool = True) -> dict[str, Any]:
    """画中画渲染：渲染由帧事件驱动，与 UI 前后台生命周期无关。"""
    st = _coerce_state(state)
    st.pip.enabled = bool(enabled)
    st.pip.set_foreground(foreground, now_ms)
    rendered = st.pip.on_frame(now_ms, has_content=frame_present) if enabled else False
    st.record("pip.render", now_ms, enabled=enabled, foreground=foreground, rendered=rendered)
    return {
        "enabled": st.pip.enabled,
        "foreground": st.pip.app_in_foreground,
        "paused_by_ui_lifecycle": st.pip.paused_by_ui_lifecycle,
        "rendered": rendered,
        "frames_rendered": st.pip.frames_rendered,
        "last_render_ms": st.pip.last_render_ms,
        "stale": st.pip.is_stale(now_ms),
    }


def vcl_bitrate_recover(state: Any, throughput_kbps: float = 1500.0,
                        loss_ratio: float = 0.0, now_ms: int = 0) -> dict[str, Any]:
    """码率控制：拥塞时乘性下降，探测良好时按吞吐回升（有升有降）。"""
    st = _coerce_state(state)
    if isinstance(state, NetworkState) and not isinstance(state, VCallState):
        net = state
    else:
        net = st.network
    sample = net.apply_probe(throughput_kbps, loss_ratio, now_ms)
    st.record("network.probe", now_ms, **sample)
    return {
        "sample": sample,
        "target_bitrate_kbps": net.target_bitrate_kbps,
        "estimate_throughput_kbps": net.estimate_throughput_kbps,
        "congestion": net.congestion,
        "samples": len(net.samples),
    }


def vcl_audio_route(state: Any, device_type: str | None = None,
                    connected: bool = True, now_ms: int = 0) -> dict[str, Any]:
    """音频路由：设备插拔回调后按蓝牙>有线>扬声器重选，并重新申请焦点。"""
    st = _coerce_state(state)
    if device_type is None:
        route = st.audio.route
        changed = False
    else:
        prev = st.audio.route
        route = st.audio.on_device_event(device_type, connected)
        changed = route != prev
    st.record("audio.route", now_ms, device=device_type, connected=connected,
              route=route, changed=changed)
    return {
        "route": route,
        "changed": changed,
        "available": sorted(st.audio.available),
        "bluetooth_sco": st.audio.bluetooth_sco,
        "focus_requests": st.audio.focus_requests,
    }


def vcl_aspect_fit(state: Any, source_size: tuple[int, int] | None = None,
                   viewport_size: tuple[int, int] | None = None,
                   orientation: int | None = None, now_ms: int = 0) -> dict[str, Any]:
    """画面比例：本地预览 cover 裁切填充，远端 contain 等比留黑，绝不拉伸。"""
    st = _coerce_state(state)
    if source_size is not None:
        st.source_size = tuple(source_size)  # type: ignore[assignment]
    if viewport_size is not None:
        st.viewport_size = tuple(viewport_size)  # type: ignore[assignment]
    if orientation is not None:
        st.orientation = int(orientation) % 360
    src = st.source_size
    vp = st.viewport_size
    # 旋转 90/270 时交换源宽高：竖屏拍摄的画面才不会被横向压扁
    if st.orientation in (90, 270):
        src = (src[1], src[0])
    src_w, src_h = float(src[0]), float(src[1])
    vp_w, vp_h = float(vp[0]), float(vp[1])
    # 等比缩放因子（同一轴、同一比例，保证不变形）
    scale_contain = min(vp_w / src_w, vp_h / src_h)
    scale_cover = max(vp_w / src_w, vp_h / src_h)
    dw_c, dh_c = src_w * scale_contain, src_h * scale_contain
    dw_v, dh_v = src_w * scale_cover, src_h * scale_cover
    local_rect = _round_rect((vp_w - dw_v) / 2, (vp_h - dh_v) / 2, dw_v, dh_v)
    remote_rect = _round_rect((vp_w - dw_c) / 2, (vp_h - dh_c) / 2, dw_c, dh_c)
    # 不变形判定：宽高缩放因子必须完全一致
    local_distortion = abs(dw_v / src_w - dh_v / src_h)
    remote_distortion = abs(dw_c / src_w - dh_c / src_h)
    st.local_mode = "cover"
    st.remote_mode = "contain"
    st.record("video.aspect", now_ms, orientation=st.orientation,
              source=list(src), viewport=list(vp))
    return {
        "orientation": st.orientation,
        "source_size": list(src),
        "viewport_size": list(vp),
        "local": {"mode": "cover", "rect": local_rect, "scale": round(scale_cover, 4)},
        "remote": {"mode": "contain", "rect": remote_rect, "scale": round(scale_contain, 4),
                   "letterbox": [round((vp_w - dw_c) / 2, 3), round((vp_h - dh_c) / 2, 3)]},
        "distortion": {"local": round(local_distortion, 6), "remote": round(remote_distortion, 6)},
        "stretched": bool(local_distortion > 1e-6 or remote_distortion > 1e-6),
    }


def vcl_device_callback(state: Any, event: Mapping[str, Any] | str = "unknown",
                        now_ms: int = 0, **payload: Any) -> dict[str, Any]:
    """设备回调统一分派，状态完全由回调驱动。"""
    st = _coerce_state(state)
    if isinstance(event, str):
        kind, data = event, dict(payload)
    else:
        data = dict(event)
        kind = str(data.pop("kind", data.pop("type", "unknown")))
    handler = _CALLBACKS.get(kind)
    if handler is None:
        st.record("device.unknown", now_ms, kind=kind)
        return {"kind": kind, "handled": False, "handled_by": None}
    result = handler(st, data, now_ms)
    st.record("device.callback", now_ms, kind=kind)
    return {"kind": kind, "handled": True, "handled_by": handler.__name__, "result": result}


def _cb_lens_switch(st: VCallState, data: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
    return vcl_preopen_lens(st, data.get("facing"), data.get("t_ms", now_ms))


def _cb_pip(st: VCallState, data: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
    return vcl_pip_render(st, data.get("enabled", True),
                          data.get("foreground", st.pip.app_in_foreground),
                          data.get("t_ms", now_ms), data.get("frame_present", True))


def _cb_lifecycle(st: VCallState, data: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
    return vcl_pip_render(st, st.pip.enabled, data.get("foreground", True),
                          data.get("t_ms", now_ms))


def _cb_audio(st: VCallState, data: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
    return vcl_audio_route(st, data.get("device_type", data.get("device")),
                           data.get("connected", True), data.get("t_ms", now_ms))


def _cb_network(st: VCallState, data: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
    return vcl_bitrate_recover(st, data.get("throughput_kbps", 1500.0),
                               data.get("loss_ratio", 0.0), data.get("t_ms", now_ms))


def _cb_orientation(st: VCallState, data: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
    return vcl_aspect_fit(st, data.get("source_size"), data.get("viewport_size"),
                          data.get("orientation", st.orientation + 90), data.get("t_ms", now_ms))


_CALLBACKS = {
    "lens.switch": _cb_lens_switch,
    "camera.switch": _cb_lens_switch,
    "pip": _cb_pip,
    "pip.enabled": _cb_pip,
    "lifecycle": _cb_lifecycle,
    "app.foreground": _cb_lifecycle,
    "audio.device": _cb_audio,
    "audio.route": _cb_audio,
    "network.probe": _cb_network,
    "network.congestion": _cb_network,
    "orientation": _cb_orientation,
    "video.orientation": _cb_orientation,
}

def build_vcall(config: Any = None) -> VCallState:
    """由配置构造通话状态。"""
    if config is None:
        config = CallConfig()
    if isinstance(config, VCallState):
        return copy.deepcopy(config)
    if not isinstance(config, CallConfig):
        data = dict(config) if isinstance(config, Mapping) else {}
        config = CallConfig(
            session_id=data.get("session_id", "vcall"),
            start_facing=data.get("start_facing", "front"),
            source_size=tuple(data.get("source_size", (1280, 720))),
            viewport_size=tuple(data.get("viewport_size", (1080, 1920))),
            orientation=int(data.get("orientation", 0)),
            pip_enabled=bool(data.get("pip_enabled", False)),
            start_bitrate_kbps=int(data.get("start_bitrate_kbps", BITRATE_START_KBPS)),
        )
    lens = LensManager(active=config.start_facing)
    net = NetworkState(target_bitrate_kbps=float(config.start_bitrate_kbps),
                       estimate_throughput_kbps=max(float(config.start_bitrate_kbps) * 1.5, 1500.0))
    state = VCallState(
        session_id=config.session_id,
        lens=lens,
        network=net,
        pip=PipState(enabled=config.pip_enabled),
        source_size=config.source_size,
        viewport_size=config.viewport_size,
        orientation=config.orientation % 360,
    )
    state.record("call.build", 0, session_id=config.session_id, facing=config.start_facing)
    return state


def load_vcall(source: Any = None) -> VCallState:
    """从 dict / JSON 字符串 / 字节恢复通话状态；空参数返回默认会话。"""
    if source is None:
        return build_vcall(CallConfig())
    if isinstance(source, VCallState):
        return copy.deepcopy(source)
    if isinstance(source, (bytes, bytearray)):
        source = source.decode("utf-8")
    if isinstance(source, str):
        text = source.strip()
        if not text:
            return build_vcall(CallConfig())
        source = json.loads(text)
    if not isinstance(source, Mapping):
        return build_vcall(CallConfig())

    data = dict(source)
    state = VCallState(session_id=str(data.get("session_id", "vcall")))
    lens_d = data.get("lens") or {}
    manager = LensManager(active=lens_d.get("active", "front"),
                          pending=lens_d.get("pending"),
                          switch_committed_ms=lens_d.get("switch_committed_ms"),
                          switch_count=int(lens_d.get("switch_count", 0)),
                          black_frame_count=int(lens_d.get("black_frame_count", 0)))
    for facing, raw in (lens_d.get("lenses") or {}).items():
        manager.lenses[facing] = LensState(**dict(raw))
    state.lens = manager
    net_d = data.get("network") or {}
    state.network = NetworkState(
        estimate_throughput_kbps=float(net_d.get("estimate_throughput_kbps", 1500.0)),
        target_bitrate_kbps=float(net_d.get("target_bitrate_kbps", BITRATE_START_KBPS)),
        congestion=bool(net_d.get("congestion", False)),
        samples=list(net_d.get("samples") or []),
    )
    pip_d = data.get("pip") or {}
    state.pip = PipState(
        enabled=bool(pip_d.get("enabled", False)),
        app_in_foreground=bool(pip_d.get("app_in_foreground", True)),
        frames_rendered=int(pip_d.get("frames_rendered", 0)),
        stale_since_ms=pip_d.get("stale_since_ms"),
        last_render_ms=pip_d.get("last_render_ms"),
        paused_by_ui_lifecycle=bool(pip_d.get("paused_by_ui_lifecycle", False)),
    )
    aud_d = data.get("audio") or {}
    state.audio = AudioState(
        available=set(aud_d.get("available") or ["speaker"]),
        route=str(aud_d.get("route", "speaker")),
        bluetooth_sco=bool(aud_d.get("bluetooth_sco", False)),
        route_changes=int(aud_d.get("route_changes", 0)),
        focus_requests=int(aud_d.get("focus_requests", 0)),
    )
    vid = data.get("video") or {}
    state.orientation = int(vid.get("orientation", 0)) % 360
    if vid.get("source_size"):
        state.source_size = tuple(vid["source_size"])
    if vid.get("viewport_size"):
        state.viewport_size = tuple(vid["viewport_size"])
    state.local_mode = str(vid.get("local_mode", "cover"))
    state.remote_mode = str(vid.get("remote_mode", "contain"))
    state.events = list(data.get("events") or [])
    return state


def render_vcall(state: Any = None, now_ms: int = 0) -> dict[str, Any]:
    """渲染一帧：产出本地/远端画面描述与当前窗口状态。"""
    st = _coerce_state(state)
    aspect = vcl_aspect_fit(st, now_ms=now_ms)
    pip = vcl_pip_render(st, st.pip.enabled, st.pip.app_in_foreground, now_ms)
    tick = st.lens.tick(now_ms)
    st.record("render.frame", now_ms, active=tick["active"], black=tick["black"])
    return {
        "t_ms": now_ms,
        "lens": tick,
        "pip": pip,
        "local": aspect["local"],
        "remote": aspect["remote"],
        "stretched": aspect["stretched"],
        "drawn": bool(tick["emitted"]),
    }


def validate_vcall(state: Any = None) -> dict[str, Any]:
    """校验运行期不变量；返回 issues 列表，空列表即通过。"""
    st = _coerce_state(state)
    issues: list[str] = []
    if st.lens.black_frame_count != 0:
        issues.append(f"black frames during lens switch: {st.lens.black_frame_count}")
    if st.pip.enabled and st.pip.paused_by_ui_lifecycle:
        issues.append("pip rendering paused by ui lifecycle")
    if not (BITRATE_MIN_KBPS <= st.network.target_bitrate_kbps <= BITRATE_MAX_KBPS):
        issues.append("bitrate out of bounds")
    if st.network.samples:
        directions = {s["direction"] for s in st.network.samples}
        if "down" in directions and "up" not in directions:
            issues.append("bitrate dropped but never recovered")
    if st.audio.route not in AUDIO_PRIORITY:
        issues.append(f"unknown audio route: {st.audio.route}")
    if st.audio.route not in st.audio.available:
        issues.append(f"route {st.audio.route} not in available devices")
    aspect = vcl_aspect_fit(st)
    if aspect["stretched"]:
        issues.append("video stretched (non-uniform scale)")
    if st.lens.active not in FACINGS:
        issues.append(f"invalid active lens: {st.lens.active}")
    st.record("validate", None, issues=list(issues))
    return {"ok": not issues, "issues": issues, "checked": 7}


def metrics_vcall(state: Any = None, now_ms: int = 0) -> dict[str, Any]:
    """采集可上报指标。"""
    st = _coerce_state(state)
    samples = st.network.samples
    up = sum(1 for s in samples if s["direction"] == "up")
    down = sum(1 for s in samples if s["direction"] == "down")
    return {
        "lens_switches": st.lens.switch_count,
        "black_frames": st.lens.black_frame_count,
        "pip_frames": st.pip.frames_rendered,
        "pip_stale": st.pip.is_stale(now_ms),
        "bitrate_kbps": round(st.network.target_bitrate_kbps, 2),
        "throughput_kbps": st.network.estimate_throughput_kbps,
        "bitrate_up": up,
        "bitrate_down": down,
        "congestion": st.network.congestion,
        "audio_route": st.audio.route,
        "audio_route_changes": st.audio.route_changes,
        "orientation": st.orientation,
        "events": len(st.events),
    }


def audit_vcall(state: Any = None) -> dict[str, Any]:
    """审计：校验 + 指标 + 事件链完整性。"""
    st = _coerce_state(state)
    validation = validate_vcall(st)
    metrics = metrics_vcall(st)
    problems = list(validation["issues"])
    if metrics["bitrate_up"] == 0 and metrics["bitrate_down"] > 0:
        problems.append("recovery missing after congestion")
    if st.pip.enabled and metrics["pip_stale"]:
        problems.append("pip window stale")
    digest = hashlib.sha256(
        json.dumps(st.to_dict(), sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return {
        "ok": not problems,
        "problems": problems,
        "validation": validation,
        "metrics": metrics,
        "events": len(st.events),
        "digest": digest,
    }


def fallback_vcall(state: Any = None, reason: str = "unspecified") -> dict[str, Any]:
    """降级：保留通话可用性的最小安全状态。"""
    st = _coerce_state(state)
    st.pip.enabled = False
    st.pip.paused_by_ui_lifecycle = False
    st.network.congestion = False
    st.network.target_bitrate_kbps = float(max(BITRATE_MIN_KBPS,
                                                min(st.network.target_bitrate_kbps,
                                                    BITRATE_START_KBPS)))
    if st.audio.route not in st.audio.available:
        st.audio.available.add("speaker")
        st.audio.route = "speaker"
    st.orientation = st.orientation % 360
    st.record("fallback", None, reason=reason)
    return {
        "ok": True,
        "reason": reason,
        "bitrate_kbps": st.network.target_bitrate_kbps,
        "audio_route": st.audio.route,
        "pip": st.pip.enabled,
        "active_lens": st.lens.active,
    }


def determinism_vcall(state: Any = None) -> dict[str, Any]:
    """确定性：两次构建/渲染得到相同摘要。"""
    st = _coerce_state(state)
    snap_a = json.dumps(st.to_dict(), sort_keys=True, default=str)
    restored = load_vcall(json.loads(snap_a))
    snap_b = json.dumps(restored.to_dict(), sort_keys=True, default=str)
    digest_a = hashlib.sha256(snap_a.encode("utf-8")).hexdigest()
    digest_b = hashlib.sha256(snap_b.encode("utf-8")).hexdigest()
    return {
        "deterministic": digest_a == digest_b,
        "digest": digest_a,
        "roundtrip_digest": digest_b,
    }


def replay_vcall(scenario: Any = None) -> dict[str, Any]:
    """按事件脚本重放一次通话，返回最终状态与审计结果。

    ``scenario`` 可以是事件列表，或形如 ``{"config": {...}, "events": [...]}``
    的映射。事件形如 ``{"kind": "lens.switch", "facing": "back", "t_ms": 0}``。
    """
    if scenario is None:
        events: Iterable[Mapping[str, Any]] = ()
        config: CallConfig = CallConfig()
    elif isinstance(scenario, Mapping):
        config = build_vcall(scenario.get("config") or CallConfig())
        events = scenario.get("events") or ()
    elif isinstance(scenario, (list, tuple)):
        config = build_vcall(CallConfig())
        events = scenario
    else:
        config = build_vcall(scenario)
        events = ()
    state = config if isinstance(config, VCallState) else build_vcall(config)
    applied: list[dict[str, Any]] = []
    for idx, ev in enumerate(events):
        if not isinstance(ev, Mapping):
            continue
        now_ms = int(ev.get("t_ms", idx * FRAME_INTERVAL_MS))
        result = vcl_device_callback(state, ev, now_ms)
        applied.append({"index": idx, "kind": result["kind"], "t_ms": now_ms,
                        "handled": result["handled"]})
    audit = audit_vcall(state)
    return {
        "applied": applied,
        "events_applied": sum(1 for a in applied if a["handled"]),
        "final": state.to_dict(),
        "audit": audit,
    }

