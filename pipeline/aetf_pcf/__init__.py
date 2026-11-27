"""深市主动 ETF PCF 适配器注册表。

深交所官网不发布结构化 PCF，数据取自各基金公司官网。
每个适配器模块实现：

    def fetch(code, date) -> {"head": {...}, "components": [...]} | None

head 字段（拿不到给 None）：date, code, cr_unit, nav, nav_per_cu,
pre_cash, est_cash, max_cash_ratio, creation_limit, redemption_limit
components 每项：{"stock_code", "stock_name", "qty", "sub_flag",
"sub_cash", "prem_rate", "disc_rate"}
"""
import importlib

ADAPTERS = {
    "南方": "nffund",
    "富国": "fullgoal",
    "大成": "dcfund",
    "鹏华": "phfund",
    "工银": "icbccs",
    "华宝": "fsfund",
    "国泰": "gtfund",
    "天弘": "thfund",
    "建信": "ccbfund",
}


def get_adapter(key):
    """按公司名短键（南方/富国/…）返回适配器模块；不存在返回 None。"""
    mod_name = ADAPTERS.get(key)
    if not mod_name:
        return None
    try:
        return importlib.import_module(f"pipeline.aetf_pcf.{mod_name}")
    except ImportError:
        return None
