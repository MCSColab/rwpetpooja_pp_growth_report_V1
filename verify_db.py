import pandas as pd
from sqlalchemy import create_engine, text

engine = create_engine('postgresql://chummuchdb:chummuchdb555@ls-a0d9d5db2b9ca903f872a3fb74666a139738a39c.cngosk2ksv87.ap-south-1.rds.amazonaws.com:5432/Chummuch-DB')

with engine.connect() as conn:
    # 1. Clean up stale/null entries
    result_null = conn.execute(text('DELETE FROM "Petpooja"."pp_growth-report" WHERE "Outlet_Name" IS NULL'))
    result_export = conn.execute(text('DELETE FROM "Petpooja"."pp_growth-report" WHERE "Outlet_Name" LIKE \'%export%\''))
    conn.commit()
    print(f"Deleted {result_null.rowcount} NULL entries and {result_export.rowcount} export entries.")

# 2. Show current valid records
df = pd.read_sql('SELECT "Month", "Outlet_Name", "Customer Paid", "Base_Price", "Gst", "Discount (₹)" FROM "Petpooja"."pp_growth-report" ORDER BY "Month" DESC', engine)
print("\nFinal Valid Database State:")
print(df.to_string(index=False))
