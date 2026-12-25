"""邮箱换绑供应商规则注册表：集中声明已启用供应商与允许的验证码发件域名。"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from account_pool.domain import SupplierKind


@dataclass(frozen=True, slots=True)
class RebindingSupplierRule:
    supplier: SupplierKind
    enabled: bool
    sender_domains: tuple[str, ...]


REBINDING_SUPPLIERS: Final[Mapping[SupplierKind, RebindingSupplierRule]] = MappingProxyType(
    {
        SupplierKind.OPENAI_CODEX: RebindingSupplierRule(
            supplier=SupplierKind.OPENAI_CODEX,
            enabled=True,
            sender_domains=("openai.com",),
        ),
        SupplierKind.ANTHROPIC_CLAUDE: RebindingSupplierRule(
            supplier=SupplierKind.ANTHROPIC_CLAUDE,
            enabled=False,
            sender_domains=(),
        ),
        SupplierKind.GOOGLE_ANTIGRAVITY: RebindingSupplierRule(
            supplier=SupplierKind.GOOGLE_ANTIGRAVITY,
            enabled=False,
            sender_domains=(),
        ),
    }
)


def rebinding_supplier_rule(supplier: SupplierKind) -> RebindingSupplierRule | None:
    return REBINDING_SUPPLIERS.get(supplier)


def is_rebinding_supplier_enabled(supplier: SupplierKind) -> bool:
    rule: Final = rebinding_supplier_rule(supplier)
    return rule is not None and rule.enabled


def sender_domains_for_supplier(supplier: SupplierKind) -> tuple[str, ...]:
    rule: Final = rebinding_supplier_rule(supplier)
    return rule.sender_domains if rule is not None and rule.enabled else ()
