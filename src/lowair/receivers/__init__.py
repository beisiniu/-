"""receivers 模块：需求格到接收屋顶的自动匹配。"""

from .service import match_receivers, match_receivers_with_report

__all__ = ["match_receivers", "match_receivers_with_report"]
