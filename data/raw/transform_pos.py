"""Transform the raw Brigade Bangalore POS CSV into the challenge-spec format.

Reads the detailed product-level CSV and aggregates by invoice to produce:
store_id, transaction_id, timestamp, basket_value_inr
"""
import csv
import sys
from collections import defaultdict
from datetime import datetime


def transform(input_path: str, output_path: str):
    invoices = defaultdict(lambda: {"timestamp": None, "total": 0.0, "store_id": "STORE_BLR_002"})

    with open(input_path, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            inv = row.get("invoice_number", "").strip()
            if not inv:
                continue
            date_str = row.get("order_date", "").strip()
            time_str = row.get("order_time", "").strip()
            total_amount = row.get("total_amount", "0").strip()

            try:
                amount = float(total_amount) if total_amount else 0.0
            except ValueError:
                amount = 0.0

            invoices[inv]["total"] += amount

            if date_str and time_str and invoices[inv]["timestamp"] is None:
                # Parse DD-MM-YYYY format
                try:
                    dt = datetime.strptime(f"{date_str} {time_str}", "%d-%m-%Y %H:%M:%S")
                    invoices[inv]["timestamp"] = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                except ValueError:
                    pass

    # Write output
    with open(output_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["store_id", "transaction_id", "timestamp", "basket_value_inr"])

        sorted_invoices = sorted(invoices.items(), key=lambda x: x[1]["timestamp"] or "")
        for i, (inv, data) in enumerate(sorted_invoices, 1):
            txn_id = f"TXN_{i:05d}"
            writer.writerow([
                data["store_id"],
                txn_id,
                data["timestamp"],
                f"{data['total']:.2f}"
            ])

    print(f"Transformed {len(invoices)} transactions -> {output_path}")


if __name__ == "__main__":
    input_csv = sys.argv[1] if len(sys.argv) > 1 else "/Users/ankit-s/Desktop/Brigade_Bangalore_10_April_26 (1)bc6219c.csv"
    output_csv = sys.argv[2] if len(sys.argv) > 2 else "data/raw/pos_transactions.csv"
    transform(input_csv, output_csv)
