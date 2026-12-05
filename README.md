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

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
