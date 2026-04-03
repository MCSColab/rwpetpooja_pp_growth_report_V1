"""
Petpooja Report Data Cleaner Module.

This module provides functionality to clean and transform Excel reports
downloaded from Petpooja, following specific business logic for normalization,
filtering, and standardization.
"""

import json
import shutil
from pathlib import Path
from datetime import datetime
from typing import Any, Dict, Optional

import pandas as pd
from execution.logger_helper import LoggerHelper


class DataCleaner:
    """Handles cleaning and transformation of Petpooja Excel reports."""

    def __init__(self, settings_path: str | Path = "settings.json") -> None:
        """
        Initialize the DataCleaner.

        Args:
            settings_path: Path to the settings.json file.
        """
        self.settings_path = Path(settings_path)
        self.settings: Dict[str, Any] = self._load_settings()
        self.logger_helper = LoggerHelper()
        self.logger = self.logger_helper.logger

        self.download_dir = Path(self.settings.get("download_dir", ".tmp/downloads"))
        self.processed_dir = Path(
            self.settings.get("processed_dir", self.download_dir / "processed")
        )
        self.processed_dir.mkdir(parents=True, exist_ok=True)
        self._cleanup_processed_files()

    def _cleanup_processed_files(self) -> None:
        """Remove processed files older than 30 days."""
        try:
            thirty_days_ago = datetime.now().timestamp() - (30 * 24 * 60 * 60)
            removed_count = 0
            
            for file_path in self.processed_dir.glob("*"):
                if file_path.is_file():
                    if file_path.stat().st_mtime < thirty_days_ago:
                        file_path.unlink()
                        removed_count += 1
            
            if removed_count > 0:
                self.logger.info(f"Cleaned up {removed_count} processed files older than 30 days.")
        except Exception as e:
            self.logger.error(f"Failed to cleanup processed files: {e}")

    def clear_download_dir(self) -> None:
        """Forcefully remove any existing XLSX or CSV files from the downloads directory."""
        try:
            removed_count = 0
            for file_path in self.download_dir.glob("*"):
                if file_path.is_file() and file_path.suffix.lower() in [".csv", ".xlsx"]:
                    file_path.unlink()
                    removed_count += 1
            if removed_count > 0:
                self.logger.info(f"Purged {removed_count} stale files from downloads directory.")
        except Exception as e:
            self.logger.error(f"Failed to clear download directory: {e}")

    def _load_settings(self) -> Dict[str, Any]:
        """Load global app settings."""
        if not self.settings_path.exists():
            return {}
        with open(self.settings_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def merge_all_reports(self) -> Optional[Path]:
        """
        Find all .csv or .xlsx reports in the download directory,
        clean/transform each, and merge them into one master file.

        Returns:
            Path to the consolidated cleaned report, or None if no files found.
        """
        files = [
            f
            for f in self.download_dir.iterdir()
            if f.is_file()
            and f.suffix.lower() in [".csv", ".xlsx"]
            and f.parent == self.download_dir
        ]

        if not files:
            self.logger.info("No reports found in download directory to merge.")
            return None

        self.logger.info(f"Found {len(files)} reports to aggregate.")
        
        all_dfs = []
        target_schema_cols = []
        
        for file_path in files:
            try:
                self.logger.info(f"Stepping into: {file_path.name}")
                df = self._read_file(file_path)
                if df is None or df.empty:
                    continue
                
                # Extract outlet name from filename components (Format: YYYY-MM-DD_OutletName_report)
                try:
                    parts = file_path.stem.split("_")
                    # If it matches our download pattern, it has at least 3 parts
                    if len(parts) >= 3:
                        outlet_name = " ".join(parts[1:-1])
                    else:
                        outlet_name = "Default"
                except Exception:
                    outlet_name = "Unknown"

                df_cleaned = self._transform_data(df, outlet_name=outlet_name)
                if df_cleaned is not None and not df_cleaned.empty:
                    all_dfs.append(df_cleaned)
                    # Keep track of requested schema columns
                    if not target_schema_cols:
                        target_schema_cols = list(df_cleaned.columns)
            except Exception as e:
                self.logger.error(f"Failed to process file {file_path.name}: {e}")

        if not all_dfs:
            self.logger.error("No valid data found after processing files.")
            return None

        # Merge all dataframes
        master_df = pd.concat(all_dfs, ignore_index=True)
        
        # Archive original files
        for file_path in files:
            try:
                shutil.move(str(file_path), str(self.processed_dir / file_path.name))
                self.logger.info(f"Archived: {file_path.name}")
            except Exception as e:
                self.logger.warning(f"Failed to archive {file_path.name}: {e}")

        # Save master file
        timestamp = datetime.now().strftime("%I_%M_%p").lower()
        output_name = f"Master_Report_{timestamp}.xlsx"
        output_path = self.download_dir / output_name
        
        master_df.to_excel(output_path, index=False)
        self.logger.info(f"Master report created: {output_path.name}")
        
        return output_path

    def _read_file(self, file_path: Path) -> Optional[pd.DataFrame]:
        """Helper to read CSV or Excel files."""
        if file_path.suffix.lower() == ".csv":
            try:
                return pd.read_csv(file_path)
            except UnicodeDecodeError:
                return pd.read_csv(file_path, encoding='windows-1252')
        else:
            try:
                header_discovery = pd.read_excel(file_path, nrows=20, header=None)
                skip_rows = 0
                for idx, row in header_discovery.iterrows():
                    values = [str(v).lower() for v in row if pd.notna(v)]
                    if "date" in values and any(word in "".join(values) for word in ["total", "orders"]):
                        skip_rows = idx
                        break
                return pd.read_excel(file_path, skiprows=skip_rows)
            except Exception:
                return pd.read_excel(file_path)

    def _transform_data(self, df: pd.DataFrame, outlet_name: str = "Unknown") -> pd.DataFrame:
        """
        Apply transformation logic to the dataframe to match the 42-column
        CamelCase database schema.

        Args:
            df: Original dataframe from Petpooja report.

        Returns:
            Transformed dataframe with calculated metrics and mapped headers.
        """
        self.logger.info("Initializing Data Transformation & Business Logic...")
        df = df.copy()

        # 0. Column Normalization (Make them robust to symbols/spaces)
        orig_cols = df.columns.tolist()
        df.columns = [
            str(c).lower()
            .replace(' ', '_')
            .replace('(', '')
            .replace(')', '')
            .replace('[', '')
            .replace(']', '')
            .replace('₹', '')
            .replace('-', '_')
            .replace('.', '')
            .strip('_')
            for c in df.columns
        ]
        self.logger.info(f"Normalized columns: {df.columns.tolist()}")

        # 4. Mandatory Numeric Conversion for ALL financial/metric columns
        # We define the list of columns that should be treated as numeric
        numeric_targets = [
            'my_amount', 'total_tax', 'discount', 'delivery_charge', 'container_charge',
            'service_charge', 'waived_off', 'round_off', 'total', 'online_tax_calculated',
            'gst_paid_by_merchant', 'gst_paid_by_ecommerce', 'non_taxable', 'amount_cgst',
            'cgst', 'amount_sgst', 'sgst', 'delivery_orders', 'delivery', 'pick_up_orders',
            'pick_up', 'dine_in_orders', 'dine_in', 'zomato_orders', 'zomato_cod',
            'zomato_other', 'swiggy_orders', 'swiggy_cod', 'swiggy_other', 'not_paid',
            'cash', 'card', 'due_payment', 'other_paytm', 'other_phonepe', 'other_googlepay',
            'other_gpay', 'other_phonepe', 'other_phonpay', 'other_upi', 'other_dine_out', 
            'other_swiggy_dine_out', 'other_paytm_deals', 'other_bank', 'other_icici',
            'other_zomato_dine_in', 'wallet_upi', 'petpooja_static_qr_wallet', 'wallet_virtual',
            'upi_amount', 'expenses', 'orders', 'upi'
        ]
        
        for col in numeric_targets:
            if col in df.columns:
                # Remove commas, currency symbols, and whitespace before conversion
                df[col] = df[col].astype(str).str.replace(',', '', regex=False).str.replace('₹', '', regex=False).str.strip()
                df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).round(2)

        # 5. Target Schema Definition (Full 54 Columns)
        target_schema_cols = [
            'Month', 'Orders', 'Invoice No', 'Base_Price', 'Discount (₹)', 
            'Net Sales (₹)(Base_Price - Discount)', 'Delivery Charge', 
            'Container Charge', 'Service Charge', 'Gst', 'Round Off', 
            'Waived Off', 'Customer Paid', 'Online Tax Calculated', 
            'GST Paid By Merchant', 'GST Paid by Ecommerce', 'Non Taxable', 
            'Amount (CGST)', 'CGST', 'Amount (SGST)', 'SGST', 
            'Delivery Orders', 'Delivery', 'Pick Up Orders', 'Pick Up', 
            'Dine In Orders', 'Dine In', 'Zomato Orders', 'Zomato COD', 
            'Zomato Other', 'Swiggy Orders', 'Swiggy COD', 'Swiggy Other', 
            'Not Paid', 'Cash', 'Card', 'Due Payment', 'Paytm', 'Phonepe', 
            'Googlepay', 'UPI', 'Dine-Out', 'Paytm_Deals', 'Bank', 
            'ICICI (EDC)', 'Zomato Dine-In', 'Wallet [UPI]', 
            'Petpooja Static QR Wallet', 'Wallet [Virtual]', 'UPI Amount', 
            'Expenses', 'Outlet_Name', 'Platform'
        ]

        # 5b. Header Mapping (Normalized -> DB Literal)
        header_map = {
            'restaurant_name': 'Outlet_Name',
            'invoice_no': 'Invoice No',
            'invoice_nos': 'Invoice No',  # Alias for plural
            'date': 'Month',
            'my_amount': 'Base_Price',
            'total_tax': 'Gst',
            'total_tax_₹': 'Gst',
            'discount': 'Discount (₹)',
            'delivery_charge': 'Delivery Charge',
            'container_charge': 'Container Charge',
            'service_charge': 'Service Charge',
            'waived_off': 'Waived Off',
            'round_off': 'Round Off',
            'total': 'Customer Paid',
            'total_₹': 'Customer Paid',
            'online_tax_calculated': 'Online Tax Calculated',
            'gst_paid_by_merchant': 'GST Paid By Merchant',
            'gst_paid_by_ecommerce': 'GST Paid by Ecommerce',
            'non_taxable': 'Non Taxable',
            'amount_cgst': 'Amount (CGST)',
            'cgst': 'CGST',
            'amount_sgst': 'Amount (SGST)',
            'sgst': 'SGST',
            'delivery_orders': 'Delivery Orders',
            'delivery': 'Delivery',
            'pick_up_orders': 'Pick Up Orders',
            'pick_up': 'Pick Up',
            'dine_in_orders': 'Dine In Orders',
            'dine_in': 'Dine In',
            'zomato_orders': 'Zomato Orders',
            'zomato_cod': 'Zomato COD',
            'zomato_other': 'Zomato Other',
            'swiggy_orders': 'Swiggy Orders',
            'swiggy_cod': 'Swiggy COD',
            'swiggy_other': 'Swiggy Other',
            'not_paid': 'Not Paid',
            'cash': 'Cash',
            'card': 'Card',
            'due_payment': 'Due Payment',
            'other_paytm': 'Paytm',
            'other_phonepe': 'Phonepe',
            'other_phonpay': 'Phonepe', # Alias for typo
            'other_gpay': 'Googlepay',  # Alias
            'other_googlepay': 'Googlepay',
            'other_upi': 'UPI',
            'upi': 'UPI Amount',
            'other_dine_out': 'Dine-Out',
            'other_swiggy_dine_out': 'Dine-Out',
            'other_paytm_deals': 'Paytm_Deals',
            'other_bank': 'Bank',
            'other_icici': 'ICICI (EDC)',
            'other_zomato_dine_in': 'Zomato Dine-In',
            'wallet_upi': 'Wallet [UPI]',
            'petpooja_static_qr_wallet': 'Petpooja Static QR Wallet',
            'wallet_virtual': 'Wallet [Virtual]',
            'upi_amount': 'UPI Amount',
            'expenses': 'Expenses',
            'orders': 'Orders'
        }
        df = df.rename(columns=header_map)

        # Handle duplicate columns after mapping (e.g. multiple aliases like other_phonepe/other_phonpay)
        # We merge them by summing their values if they are duplicate
        if df.columns.duplicated().any():
            self.logger.info(f"Merging duplicate columns: {df.columns[df.columns.duplicated()].tolist()}")
            # Group by column name and take the first for non-numeric, or sum for numeric
            # But simpler: just sum everything that is numeric, and take first for others
            new_df = pd.DataFrame(index=df.index)
            for col in df.columns.unique():
                cols_data = df[[col]]
                if cols_data.shape[1] > 1:
                    # If multiple columns with same name, sum if numeric, else take first
                    if col in target_schema_cols and col not in ['Month', 'Outlet_Name', 'Platform', 'Invoice No']:
                        new_df[col] = cols_data.sum(axis=1)
                    else:
                        new_df[col] = cols_data.iloc[:, 0]
                else:
                    new_df[col] = cols_data.iloc[:, 0]
            df = new_df

        # Remove rows that don't have a date-like Month (e.g. "Total", "Avg")
        if 'Month' in df.columns:
            # Keep only rows where Month contains at least one digit
            df = df[df['Month'].astype(str).str.contains(r'\d', na=False)]

        # Inject Platform & Outlet Name
        df['Outlet_Name'] = outlet_name
        df['Platform'] = 'Petpooja'
        
        for col in target_schema_cols:
            if col not in df.columns:
                df[col] = 0 if col not in ['Month', 'Outlet_Name', 'Platform', 'Invoice No'] else None
        
        # Financial Calculations (Specific to Summary Reports)
        if 'Base_Price' in df.columns and 'Discount (₹)' in df.columns:
            df['Net Sales (₹)(Base_Price - Discount)'] = (df['Base_Price'] - df['Discount (₹)']).round(2)
        
        # Ensure Month is string for DB
        df['Month'] = pd.to_datetime(df.get('Month')).dt.strftime('%Y-%m-%d')
        
        self.logger.info(f"Transformation complete. DataFrame shape: {df.shape}")
        return df[target_schema_cols]


def run_cleaner() -> None:
    """Entry point for testing the cleaner."""
    cleaner = DataCleaner()
    cleaner.merge_all_reports()


if __name__ == "__main__":
    run_cleaner()
