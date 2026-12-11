# SPDX-License-Identifier: Apache-2.0
"""生成一份**中文**电商样例库（SQLite），用于验证中文表名/列名/取值下的本体与问答。

表与业务含义：
- 客户：客户ID、客户名称、城市、注册时间
- 商品：商品ID、商品名称、品类、单价
- 订单：订单ID、客户ID、下单日期、订单状态、订单金额
- 订单明细：明细ID、订单ID、商品ID、数量、单价、小计

用法：python scripts/make_chinese_demo_sqlite.py --out temp/中文电商.sqlite
"""

from __future__ import annotations

import argparse
import os
import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

CITIES = ["南京", "苏州", "杭州", "上海", "北京", "广州", "成都", "武汉"]
CATEGORIES = ["数码", "家电", "图书", "服饰", "食品"]
PRODUCTS = {
    "数码": ["无线耳机", "机械键盘", "移动电源", "智能手表", "蓝牙音箱"],
    "家电": ["空气净化器", "电饭煲", "微波炉", "扫地机器人"],
    "图书": ["数据结构教程", "机器学习入门", "经济学原理"],
    "服饰": ["羽绒服", "运动鞋", "牛仔裤"],
    "食品": ["坚果礼盒", "云南咖啡", "有机牛奶"],
}
STATUSES = ["已完成", "已发货", "已取消"]


def build(out_path: Path, orders: int = 800, seed: int = 7) -> None:
    random.seed(seed)
    if out_path.exists():
        out_path.unlink()
    conn = sqlite3.connect(out_path)
    try:
        conn.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE "客户" (
                "客户ID" INTEGER PRIMARY KEY,
                "客户名称" TEXT NOT NULL,
                "城市" TEXT NOT NULL,
                "注册时间" TEXT NOT NULL
            );
            CREATE TABLE "商品" (
                "商品ID" INTEGER PRIMARY KEY,
                "商品名称" TEXT NOT NULL,
                "品类" TEXT NOT NULL,
                "单价" REAL NOT NULL
            );
            CREATE TABLE "订单" (
                "订单ID" INTEGER PRIMARY KEY,
                "客户ID" INTEGER NOT NULL,
                "下单日期" TEXT NOT NULL,
                "订单状态" TEXT NOT NULL,
                "订单金额" REAL NOT NULL,
                FOREIGN KEY ("客户ID") REFERENCES "客户"("客户ID")
            );
            CREATE TABLE "订单明细" (
                "明细ID" INTEGER PRIMARY KEY,
                "订单ID" INTEGER NOT NULL,
                "商品ID" INTEGER NOT NULL,
                "数量" INTEGER NOT NULL,
                "单价" REAL NOT NULL,
                "小计" REAL NOT NULL,
                FOREIGN KEY ("订单ID") REFERENCES "订单"("订单ID"),
                FOREIGN KEY ("商品ID") REFERENCES "商品"("商品ID")
            );
            """
        )

        customers = []
        for cid in range(1, 121):
            city = random.choice(CITIES)
            registered = date(2013, 1, 1) + timedelta(days=random.randint(0, 900))
            customers.append((cid, f"客户{cid:03d}", city, registered.isoformat()))
        conn.executemany('INSERT INTO "客户" VALUES (?,?,?,?)', customers)

        products = []
        pid = 1
        for category, names in PRODUCTS.items():
            for name in names:
                price = round(random.uniform(20, 4000), 2)
                products.append((pid, name, category, price))
                pid += 1
        conn.executemany('INSERT INTO "商品" VALUES (?,?,?,?)', products)
        price_by_product = {row[0]: row[3] for row in products}

        order_rows = []
        detail_rows = []
        detail_id = 1
        for oid in range(1, orders + 1):
            customer_id = random.randint(1, len(customers))
            ordered_at = date(2014, 6, 1) + timedelta(days=random.randint(0, 900))
            status = random.choices(STATUSES, weights=[0.86, 0.09, 0.05])[0]
            total = 0.0
            for _ in range(random.randint(1, 5)):
                product_id = random.randint(1, len(products))
                quantity = random.randint(1, 4)
                unit_price = price_by_product[product_id]
                subtotal = round(unit_price * quantity, 2)
                total += subtotal
                detail_rows.append(
                    (detail_id, oid, product_id, quantity, unit_price, subtotal)
                )
                detail_id += 1
            order_rows.append(
                (oid, customer_id, ordered_at.isoformat(), status, round(total, 2))
            )
        conn.executemany('INSERT INTO "订单" VALUES (?,?,?,?,?)', order_rows)
        conn.executemany('INSERT INTO "订单明细" VALUES (?,?,?,?,?,?)', detail_rows)
        conn.commit()

        for table in ("客户", "商品", "订单", "订单明细"):
            count = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            print(f"{table}: {count} 行")

        # 给中文验证留一条可精确核对的答案：南京数码品类在 2015 年 6 月的销售额
        sql = """
        SELECT ROUND(SUM(d."小计"), 2) AS 销售额, COUNT(*) AS 明细行数
        FROM "订单明细" d
        JOIN "订单" o ON d."订单ID" = o."订单ID"
        JOIN "客户" c ON o."客户ID" = c."客户ID"
        JOIN "商品" p ON d."商品ID" = p."商品ID"
        WHERE c."城市" = '南京' AND p."品类" = '数码'
          AND o."下单日期" >= '2015-06-01' AND o."下单日期" < '2015-07-01'
          AND o."订单状态" <> '已取消'
        """
        print("基准答案（南京 / 数码 / 2015-06，排除已取消）：", conn.execute(sql).fetchone())
    finally:
        conn.close()
    print(f"输出: {out_path} ({out_path.stat().st_size / 1024:.0f} KB)")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="temp/中文电商.sqlite")
    parser.add_argument("--orders", type=int, default=800)
    args = parser.parse_args()
    out = Path(args.out).resolve()
    os.makedirs(out.parent, exist_ok=True)
    build(out, orders=args.orders)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
