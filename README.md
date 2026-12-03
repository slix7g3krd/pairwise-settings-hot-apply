# pairwise-settings-hot-apply

## 领域

应用开发

## 主题

设置即时生效与重启提示

## 说明

生效按订阅广播、文案按缓存失效、保存按版本合并。

## 目录

- `desktop/__init__.py`
- `desktop/settingsapply.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_settingsapply.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
