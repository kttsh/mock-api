"""受注照会のデータを、乱数の種から機械的に作る。

同じ種なら、何度作っても同じデータになる。実在の会社や取引を思わせる値は作らない。
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from .models import ORDER_STATUSES, SITES

ORDER_COUNT = 2000
CUSTOMER_COUNT = 40
FIRST_ORDER_DATE = date(2026, 10, 1)
LAST_ORDER_DATE = date(2027, 1, 31)

# 得意先の名前は、架空とすぐ分かる語を組み合わせて作る（5 × 8 = 40 社）
CUSTOMER_PREFIXES = ("サンプル", "テスト", "見本", "模擬", "架空")
CUSTOMER_SUFFIXES = ("精機", "工業", "商事", "電機", "物産", "化学", "製作所", "産業")

# 品目。PRD は製品（台）、PRT は部品（個）
PRODUCT_BASES = ("制御盤ユニット", "操作パネル", "電源ユニット", "搬送モジュール", "計測ユニット", "駆動ユニット")
PRODUCT_TYPES = ("A型", "B型", "C型", "D型", "E型")
PART_BASES = ("冷却ファン", "端子台", "接続ケーブル", "取付金具", "近接センサ", "リレー")
PART_SIZES = ("S", "M", "L", "XL", "特注")

# 状態の出やすさ（受付、引当済み、出荷済み、請求済み、取消）
STATUS_WEIGHTS = (20, 20, 25, 25, 10)


@dataclass(frozen=True)
class Item:
    code: str
    name: str
    unit: str
    unit_price: int


def make_customers() -> list[tuple[str, str]]:
    """得意先 40 社（コードと名前）。「株式会社」を前に付けるか後に付けるかは交互にする。"""
    customers = []
    for i in range(CUSTOMER_COUNT):
        base = CUSTOMER_PREFIXES[i % len(CUSTOMER_PREFIXES)] + CUSTOMER_SUFFIXES[i // len(CUSTOMER_PREFIXES)]
        name = f"株式会社{base}" if i % 2 == 0 else f"{base}株式会社"
        customers.append((f"C-{10001 + i}", name))
    return customers


def make_items(rng: random.Random) -> list[Item]:
    product_names = [f"{b} {t}" for b in PRODUCT_BASES for t in PRODUCT_TYPES]
    part_names = [f"{b} {s}" for b in PART_BASES for s in PART_SIZES]
    product_numbers = rng.sample(range(10000, 100000), len(product_names))
    part_numbers = rng.sample(range(10000, 100000), len(part_names))
    items = [
        Item(f"PRD-{n:05d}", name, "台", rng.randrange(50_000, 900_001, 1_000))
        for n, name in zip(product_numbers, product_names)
    ]
    items += [
        Item(f"PRT-{n:05d}", name, "個", rng.randrange(200, 50_001, 100)) for n, name in zip(part_numbers, part_names)
    ]
    return items


def _fragment(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class OrderBook:
    """作った受注と明細。応答を速く返すため、1 件ずつ JSON にしたものも持つ。"""

    def __init__(self, orders: list[dict[str, Any]], lines: dict[str, list[dict[str, Any]]]) -> None:
        self.orders = orders
        self.lines = lines
        self._by_id = {o["orderId"]: o for o in orders}
        self._order_json = {o["orderId"]: _fragment(o) for o in orders}
        self._lines_json = {oid: _fragment(ls) for oid, ls in lines.items()}
        # 絞り込みに使う値と、JSON の断片
        self._index = [(o["orderDate"], o["siteCode"], o["status"], self._order_json[o["orderId"]]) for o in orders]

    def query(
        self,
        date_from: str | None,
        date_to: str | None,
        site_code: str | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[int, list[bytes]]:
        """条件に合う件数と、offset から limit 件の JSON の断片を返す。日付は YYYY-MM-DD の文字列で比べる。"""
        matched = [
            frag
            for (d, site, st, frag) in self._index
            if (date_from is None or d >= date_from)
            and (date_to is None or d <= date_to)
            and (site_code is None or site == site_code)
            and (status is None or st == status)
        ]
        return len(matched), matched[offset : offset + limit]

    def get(self, order_id: str) -> dict[str, Any] | None:
        return self._by_id.get(order_id)

    def order_json(self, order_id: str) -> bytes | None:
        return self._order_json.get(order_id)

    def lines_json(self, order_id: str) -> bytes | None:
        return self._lines_json.get(order_id)


def generate(seed: int) -> OrderBook:
    """受注 2,000 件と明細を作る。受注番号は受注日の順に、年ごとの 6 桁の連番にする。"""
    rng = random.Random(seed)
    customers = make_customers()
    items = make_items(rng)
    site_codes = list(SITES)
    statuses = list(ORDER_STATUSES)

    span = (LAST_ORDER_DATE - FIRST_ORDER_DATE).days
    order_dates = sorted(FIRST_ORDER_DATE + timedelta(days=rng.randint(0, span)) for _ in range(ORDER_COUNT))

    orders: list[dict[str, Any]] = []
    lines: dict[str, list[dict[str, Any]]] = {}
    next_number: dict[int, int] = {}
    for order_date in order_dates:
        number = next_number.get(order_date.year, 0) + 1
        next_number[order_date.year] = number
        order_id = f"SO-{order_date.year}-{number:06d}"

        customer_code, customer_name = rng.choice(customers)
        site_code = rng.choice(site_codes)
        status = rng.choices(statuses, weights=STATUS_WEIGHTS)[0]
        delivery = order_date + timedelta(days=rng.randint(7, 30))

        order_lines = []
        for line_no, item in enumerate(rng.sample(items, rng.randint(1, 5)), start=1):
            quantity = rng.randint(1, 5) if item.unit == "台" else rng.randint(1, 50)
            order_lines.append(
                {
                    "lineNo": line_no,
                    "itemCode": item.code,
                    "itemName": item.name,
                    "quantity": quantity,
                    "unit": item.unit,
                    "unitPrice": item.unit_price,
                    "amount": quantity * item.unit_price,
                }
            )

        orders.append(
            {
                "orderId": order_id,
                "orderDate": order_date.isoformat(),
                "customerCode": customer_code,
                "customerName": customer_name,
                "siteCode": site_code,
                "siteName": SITES[site_code],
                "status": status,
                "statusLabel": ORDER_STATUSES[status],
                "requestedDeliveryDate": delivery.isoformat(),
                "totalAmount": sum(line["amount"] for line in order_lines),
                "currency": "JPY",
            }
        )
        lines[order_id] = order_lines

    return OrderBook(orders, lines)
