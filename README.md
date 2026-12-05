# pairwise-videocall-camera

## 领域

应用开发

## 主题

视频通话摄像头与画中画

## 说明

切换按预打开、码率按探测、音频按路由。

## 目录

- `mobile/__init__.py`
- `mobile/vcall.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_vcall.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 实现要点

- `vcl_preopen_lens`：先预打开目标镜头，首帧就绪后原子提交；旧镜头在 250ms 重叠
  窗口内继续出帧，`black_frame_count` 恒为 0。
- `vcl_pip_render`：渲染由帧到达事件驱动，与 App 前后台生命周期解耦。
- `vcl_bitrate_recover`：拥塞时乘性下降、探测良好时按吞吐回升，码率有降有升。
- `vcl_audio_route`：设备插拔回调后按 蓝牙 > 有线耳机 > 扬声器 重选并重申请焦点。
- `vcl_aspect_fit`：本地 cover 裁切填充、远端 contain 等比留黑，旋转 90/270 时交换源宽高。
- `vcl_device_callback`：设备/生命周期/网络/旋转事件统一分派给上述能力。

## 运行

```bash
python -m pytest -q
```

当前状态：15 个用例全部通过。
