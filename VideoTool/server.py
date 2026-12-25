# -*- coding: utf-8 -*-
"""video-downloader 后端入口（兼容门面）。

历史版本把全部逻辑写在 server.py 一个文件里；现已按职责拆分为：

    core.py            路径、配置、日志、常量、异常与通用工具
    urls.py            链接识别、平台判定与抖音响应校验
    downloader.py      流式写盘、音频抽取、图集任务等下载原语
    assets.py          壁纸、封面与文案资产
    tasks.py           Task 模型、解析入口 build_info、任务调度
    api.py             本地 HTTP 服务、路由与启动入口
    platforms/         各平台解析与下载（bilibili / kuaishou / sph / douyin / generic）

本模块保留 `import server` / `server.xxx` 的旧用法：把上述模块的全部名字
重新导出到自己的命名空间，并作为 `python server.py` 与 launch.py 的入口。
对 `server.xxx` 的赋值（包括测试里的 unittest.mock.patch.object）会同步到
所有持有该名字的子模块，等价于单文件时代的全局命名空间语义。
"""
from __future__ import annotations

import sys
import types

import still_media  # noqa: F401  兼容 server.still_media

import api
import assets
import core
import downloader
import tasks
import urls
from platforms import bilibili, douyin, generic, kuaishou, sph, sph_login

_MODULES = (
    core, urls, downloader, assets, tasks, api,
    bilibili, kuaishou, sph, sph_login, douyin, generic,
)

for _module in _MODULES:
    for _name in dir(_module):
        if not _name.startswith("__"):
            globals().setdefault(_name, getattr(_module, _name))


class _Facade(types.ModuleType):
    """把对门面属性的赋值转发给所有同名子模块属性，保持旧测试/调用方的 patch 语义。"""

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name.startswith("__"):
            return
        for module in _MODULES:
            if name in vars(module):
                setattr(module, name, value)


sys.modules[__name__].__class__ = _Facade


if __name__ == "__main__":
    serve()
