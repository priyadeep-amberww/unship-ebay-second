import os
import pandas as pd
import numpy as np
from multiprocessing import Pool, cpu_count
import logging
import time
import sys
from discord_webhook import DiscordWebhook, DiscordEmbed
import requests
from io import BytesIO
from datetime import datetime, timedelta
import pytz  # Added for timezone conversions
import pymysql
from sqlalchemy import create_engine
# Import FedEx API functions from the separate module
from fedex_api import (
    get_fedex_access_token, validate_address, enhance_validation,
    is_valid_address_for_validation, normalize_state_code, normalize_postal_code
)

# Set up logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# Discord webhook URL
DISCORD_WEBHOOK_URL = 'https://canary.discord.com/api/webhooks/1329854932442026045/F3g_x1y8a84A0jdKs5Oeh2HM03MvKgLpBQC0HgaRm2mAaEPio_8B8MKrV3vvcH7y2xZw'

# Function to send logs to Discord
def send_to_discord(message, title="Unshipped Orders Log", color=0x00FF00):
    webhook = DiscordWebhook(url=DISCORD_WEBHOOK_URL)
    embed = DiscordEmbed(title=title, description=message, color=color)
    webhook.add_embed(embed)
    webhook.execute()

# Database configuration
DB_CONFIG = {
    'host': 'panel.blockerindia.tech',
    'port': 3306,
    'user': 'u4_hZqRH9DSOU',
    'password': '821iyH8Ojv=OgVs71O.rV+T^',
    'database': 's4_newskus'
}
# Function to establish a database connection
def get_db_connection():
    try:
        connection = pymysql.connect(
            host=DB_CONFIG['host'],
            port=DB_CONFIG['port'],
            user=DB_CONFIG['user'],
            password=DB_CONFIG['password'],
            database=DB_CONFIG['database']
        )
        return connection
    except Exception as e:
        logging.error(f"Error connecting to database: {e}")
        send_to_discord(f"Error connecting to database: {e}", title="Database Connection Error", color=0xFF0000)
        return None

# Function to store new_sku data in the database
def store_new_skus_in_db(new_skus_orders, marketplace):
    connection = get_db_connection()
    if not connection:
        return

    try:
        cursor = connection.cursor()

        # Check if the column exists; add it if not
        cursor.execute("SHOW COLUMNS FROM new_skus LIKE 'our_cost_price'")
        if not cursor.fetchone():
            cursor.execute("ALTER TABLE new_skus ADD COLUMN our_cost_price VARCHAR(255) DEFAULT NULL")

        # Create table if it doesn't exist (with new column)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS new_skus (
                id INT AUTO_INCREMENT PRIMARY KEY,
                order_id VARCHAR(255) NOT NULL,
                sku VARCHAR(255) NOT NULL,
                vendor_name VARCHAR(255),
                marketplace VARCHAR(50) NOT NULL,
                qc_status VARCHAR(50) DEFAULT 'Not Verified',
                remarks_notes TEXT DEFAULT NULL,
                qc_done_by VARCHAR(255) DEFAULT NULL,
                our_cost_price VARCHAR(255) DEFAULT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE KEY unique_order_sku (order_id, sku)
            )
        ''')
        connection.commit()

        # Insert new SKU data into the database
        for _, row in new_skus_orders.iterrows():
            cursor.execute('''
                INSERT IGNORE INTO new_skus (
                    order_id, sku, vendor_name, marketplace, our_cost_price
                ) VALUES (%s, %s, %s, %s, %s)
            ''', (
                row['order-id'],
                row['sku'],
                row['vendor_name'],
                marketplace,
                row.get('our_cost_price', None)
            ))

        connection.commit()
        logging.info(f"Stored {len(new_skus_orders)} new SKUs for {marketplace} in the database.")
    except Exception as e:
        logging.error(f"Error storing new SKUs in database: {e}")
        send_to_discord(f"Error storing new SKUs in database for {marketplace}: {e}", title="Database Error", color=0xFF0000)
    finally:
        if connection:
            connection.close()

# ===== FEDEX API ADDRESS VALIDATION =====
# Function to validate and enhance address using FedEx API for eBay
def validate_and_enhance_ebay_address(row):
    """Validate eBay address and add validity/corrected address columns"""
    address_data = {
        'recipient-name': str(row.get('Ship To Name', '')).strip() if pd.notna(row.get('Ship To Name', '')) else '',
        'ship-address-1': str(row.get('Ship To Address 1', '')).strip() if pd.notna(row.get('Ship To Address 1', '')) else '',
        'ship-address-2': str(row.get('Ship To Address 2', '')).strip() if pd.notna(row.get('Ship To Address 2', '')) else '',
        'ship-city': str(row.get('Ship To City', '')).strip() if pd.notna(row.get('Ship To City', '')) else '',
        'ship-state': str(row.get('Ship To State', '')).strip() if pd.notna(row.get('Ship To State', '')) else '',
        'ship-postal-code': str(row.get('Ship To Zip', '')).strip() if pd.notna(row.get('Ship To Zip', '')) else '',
        'ship-country': row.get('Ship To Country', 'US')
    }
    
    address_modified = False
    
    raw_state = address_data['ship-state']
    raw_city = address_data['ship-city']
    
    # Check if city is in state field for territories
    territory_cities = ['pago pago', 'pagopago', 'hagatna', 'agana', 'saipan', 'san juan', 'charlotte amalie', 'st. thomas', 'st thomas']
    if raw_state.lower() in territory_cities:
        logging.warning(f"Territory city '{raw_state}' detected in state field - this should be in city field. Address: {address_data['ship-address-1']}, {raw_city}")
        return {
            'address_validity': 'INVALID', 
            'corrected_address': f'Territory city "{raw_state}" incorrectly used as state. Should be in city field.'
        }
    
    # Store the original state name for later use in display
    original_state_name = raw_state
    
    # Normalize state code for API validation only
    normalized_state = normalize_state_code(raw_state)
    address_data['ship-state'] = normalized_state
    
    # Store the original state name in a separate field
    address_data['original-state-name'] = original_state_name
    
    # Only consider it modified if it's a 2-letter code that changed
    if len(raw_state) == 2 and raw_state != normalized_state:
        address_modified = True
    
    raw_postal = address_data['ship-postal-code']
    normalized_postal = normalize_postal_code(raw_postal)
    address_data['ship-postal-code'] = normalized_postal
    
    if raw_postal != normalized_postal:
        address_modified = True

    if normalized_state == "XX":
        logging.warning(f"Invalid state code in address: {address_data['ship-address-1']}, {address_data['ship-city']}, {raw_state}")
        return {'address_validity': 'INVALID', 'corrected_address': f'Invalid State Code: {raw_state}'}

    if not is_valid_address_for_validation(address_data):
        logging.warning(f"Insufficient address data for validation: {address_data}")
        return {'address_validity': 'INVALID', 'corrected_address': 'Insufficient Address Data'}

    try:
        access_token = get_fedex_access_token()
        if not access_token:
            logging.error("Failed to get FedEx access token")
            return {'address_validity': 'INVALID', 'corrected_address': 'Token Error'}
        
        validation_result = validate_address(access_token, address_data)
        
        enhanced_result = enhance_validation(validation_result, address_data)
        
        validity = enhanced_result.get('customValidationStatus', 'INVALID')
        
        # If there's a detailed modification reason, use it instead of just "MODIFIED"
        detailed_validity = validity
        if validity == 'MODIFIED' and 'modificationReason' in enhanced_result:
            detailed_validity = enhanced_result['modificationReason']
        
        corrected = ""
        
        recipient_name = str(address_data.get('recipient-name', '')).strip()
        
        original_street = str(address_data.get('ship-address-1', '')).strip()
        if str(address_data.get('ship-address-2', '')).strip():
            original_street += " " + str(address_data.get('ship-address-2', '')).strip()
        
        if validity == 'INVALID':
            invalid_reason = enhanced_result.get('invalidReason', 'Unknown reason')
            
            # Use original state name for display
            state_for_display = address_data.get('original-state-name', address_data.get('ship-state', ''))
            orig_address = f"{original_street}, {address_data.get('ship-city', '')}, {state_for_display} {address_data.get('ship-postal-code', '')}"
            corrected = f"Invalid address: {orig_address} - {invalid_reason}"
            
            if 'resolvedAddress' in enhanced_result:
                address_data = enhanced_result['resolvedAddress']
            elif 'suggestedAddress' in enhanced_result:
                address_data = enhanced_result['suggestedAddress']
                
        elif validity == 'MODIFIED':  # Use original validity for logic checks
            # Handle both suggestedAddress and resolvedAddress for MODIFIED status
            if 'suggestedAddress' in enhanced_result:
                address_data = enhanced_result['suggestedAddress']
            elif 'resolvedAddress' in enhanced_result:
                address_data = enhanced_result['resolvedAddress']
            else:
                return {'address_validity': 'INVALID', 'corrected_address': 'Missing Address Data'}
            
            street_lines = address_data.get('streetLines', []) or address_data.get('streetLinesToken', [])
            
            if street_lines and any(street_lines):
                street_address = ' '.join([line for line in street_lines if line])
            else:
                street_address = original_street
            
            recipient_prefix = f"{recipient_name} " if recipient_name else ""
            # Use the original city instead of the FedEx-suggested city
            original_city = row.get('Ship To City', '')
            # Use original state name for display
            state_for_display = row.get('original-state-name', address_data.get('stateOrProvinceCode', ''))
            corrected = f"{recipient_prefix}{street_address}, {original_city}, {state_for_display} {address_data.get('postalCode', '')}"
            
        elif validity == 'VALID':
            if address_modified:
                validity = 'MODIFIED'
                detailed_validity = 'MODIFIED'  # Update detailed validity too
                
            if 'resolvedAddress' in enhanced_result:
                resolved = enhanced_result['resolvedAddress']
                
                street_lines = resolved.get('streetLines', []) or resolved.get('streetLinesToken', [])
                
                if street_lines and any(street_lines):
                    street_address = ' '.join([line for line in street_lines if line])
                else:
                    street_address = original_street
                
                recipient_prefix = f"{recipient_name} " if recipient_name else ""
                # Use the original city instead of the FedEx-suggested city
                original_city = row.get('Ship To City', '')
                # Use original state name for display if available
                state_for_display = row.get('original-state-name', resolved.get('stateOrProvinceCode', ''))
                corrected = f"{recipient_prefix}{street_address}, {original_city}, {state_for_display} {resolved.get('postalCode', '')}"
        
        return {
            'address_validity': detailed_validity,  # Use detailed validity instead of original
            'corrected_address': corrected if validity != 'VALID' or address_modified else ''
        }
    except Exception as e:
        logging.error(f"Address validation failed: {e}")
        return {'address_validity': 'INVALID', 'corrected_address': 'Validation Error'}

# Function to enhance eBay dataframe with address validation
def enhance_ebay_with_address_validation(df, max_retries=3, retry_delay=5):
    """Enhanced eBay address validation with FedEx API"""
    if df.empty:
        return df
    
    df['address_validity'] = 'UNKNOWN'
    df['corrected_address'] = ''
    
    total_rows = len(df)
    logging.info(f"Starting eBay address validation for {total_rows} addresses...")
    
    valid_count = 0
    modified_count = 0
    invalid_count = 0
    error_count = 0
    
    for idx, row in df.iterrows():
        retry_count = 0
        success = False
        
        current_row = idx + 1
        
        while retry_count < max_retries and not success:
            try:
                result = validate_and_enhance_ebay_address(row)
                df.at[idx, 'address_validity'] = result['address_validity']
                df.at[idx, 'corrected_address'] = result['corrected_address']
                success = True
                
                validity = result['address_validity']
                
                if validity == 'VALID':
                    valid_count += 1
                    logging.info(f"eBay Address {current_row}/{total_rows}: VALID")
                elif validity == 'MODIFIED':
                    modified_count += 1
                    logging.info(f"eBay Address {current_row}/{total_rows}: MODIFIED")
                else:
                    invalid_count += 1
                    logging.info(f"eBay Address {current_row}/{total_rows}: INVALID")
                    
            except Exception as e:
                retry_count += 1
                logging.warning(f"Retry {retry_count}/{max_retries} for eBay address {current_row}/{total_rows} due to error: {e}")
                if retry_count < max_retries:
                    time.sleep(retry_delay)
                else:
                    error_count += 1
                    logging.error(f"Failed to validate eBay address after {max_retries} attempts for address {current_row}/{total_rows}")
                    df.at[idx, 'address_validity'] = 'ERROR'
                    df.at[idx, 'corrected_address'] = f'Validation failed after {max_retries} retries'
    
    summary = f"""
    ===== eBay Address Validation Summary =====
    Total addresses processed: {total_rows}
    Valid addresses: {valid_count} ({(valid_count/total_rows)*100:.1f}%)
    Modified addresses: {modified_count} ({(modified_count/total_rows)*100:.1f}%)
    Invalid addresses: {invalid_count} ({(invalid_count/total_rows)*100:.1f}%)
    Errors during validation: {error_count} ({(error_count/total_rows)*100:.1f}%)
    ============================================
    """
    logging.info(summary)
    
    try:
        send_to_discord(summary, title="eBay Address Validation Summary", color=0x00FF00)
    except Exception as e:
        logging.error(f"Failed to send eBay validation summary to Discord: {e}")
    
    return df

# ===== FLAGS VALIDATION FUNCTIONS =====
def perform_inventory_validation(df):
    """
    Inventory Validation (RED Flag):
    Check if vendor_qty is less than ordered qty for each SKU
    """
    red_flags = []
    
    if df.empty:
        return red_flags
    
    for _, row in df.iterrows():
        try:
            ordered_qty = float(row.get('Quantity', 0))  # eBay uses 'Quantity' instead of 'quantity-purchased'
            vendor_qty = float(row.get('vendor_qty', 0))
            
            if vendor_qty < ordered_qty:
                red_flags.append({
                    'order_id': row.get('order-id', ''),
                    'sku': row.get('sku', ''),
                    'vendor_name': row.get('vendor_name', ''),
                    'flag_type': 'RED',
                    'reason': 'OOS',
                    'ordered_qty': ordered_qty,
                    'vendor_qty': vendor_qty
                })
        except (ValueError, TypeError):
            # Skip rows with invalid quantity data
            continue
    
    return red_flags

def perform_multipack_validation(df):
    """
    Multipack Validation (YELLOW Flag):
    Check if multipack_qty > 1 for each SKU
    """
    yellow_flags = []
    
    if df.empty:
        return yellow_flags
    
    for _, row in df.iterrows():
        try:
            multipack_qty = float(row.get('multipack_qty', 1))
            
            if multipack_qty > 1:
                yellow_flags.append({
                    'order_id': row.get('order-id', ''),
                    'sku': row.get('sku', ''),
                    'vendor_name': row.get('vendor_name', ''),
                    'flag_type': 'YELLOW',
                    'reason': 'Multipack Item',
                    'multipack_qty': multipack_qty
                })
        except (ValueError, TypeError):
            # Skip rows with invalid multipack data
            continue
    
    return yellow_flags

def perform_shipping_validation(df):
    """
    Shipping Validation (YELLOW Flag):
    1. Check if shipping_price > 100 for each SKU
    2. Check if shipping_type contains 'LTL' or 'BOL'
    """
    yellow_flags = []
    
    if df.empty:
        return yellow_flags

    for _, row in df.iterrows():
        # Check for high shipping cost
        try:
            shipping_price = float(row.get('shipping_price', 0))
            
            if shipping_price > 100:
                yellow_flags.append({
                    'order_id': row.get('order-id', ''),
                    'sku': row.get('sku', ''),
                    'vendor_name': row.get('vendor_name', ''),
                    'flag_type': 'YELLOW',
                    'reason': 'High Shipping Cost',
                    'shipping_price': shipping_price
                })
        except (ValueError, TypeError):
            # Skip rows with invalid shipping price data
            pass
        
        # Check for LTL or BOL shipping type
        shipping_type = str(row.get('shipping_type', '')).upper()
        if 'LTL' in shipping_type or 'BOL' in shipping_type:
            yellow_flags.append({
                'order_id': row.get('order-id', ''),
                'sku': row.get('sku', ''),
                'vendor_name': row.get('vendor_name', ''),
                'flag_type': 'YELLOW',
                'reason': 'Special Shipping Type',
                'shipping_type': shipping_type
            })

    return yellow_flags

def perform_order_status_validation(df):
    """
    Order Status Validation for eBay:
    Since eBay doesn't have is-buyer-requested-cancellation or is-replacement-order fields,
    this function will be a placeholder for future eBay-specific validations
    """
    flags = []
    
    if df.empty:
        return flags
    
    # eBay-specific order status checks can be added here in the future
    # For now, return empty list since eBay CSV doesn't have these fields
    
    return flags

def perform_address_validation(df):
    """
    Address Validation (RED/YELLOW Flag):
    Check if address_validity is 'INVALID' (RED) or 'MODIFIED' (YELLOW) for each order
    """
    flags = []
    
    if df.empty:
        return flags
    
    # Debug: Check what address_validity values exist
    if 'address_validity' in df.columns:
        unique_validities = df['address_validity'].unique()
        logging.info(f"eBay Address validity values found: {unique_validities}")
    else:
        logging.warning("address_validity column not found in eBay dataframe")
        return flags
    
    for _, row in df.iterrows():
        address_validity = str(row.get('address_validity', '')).upper()
        corrected_address = str(row.get('corrected_address', 'N/A'))
        
        # Check for truly INVALID addresses
        if (address_validity == 'INVALID' or 
            ('INVALID ADDRESS' in corrected_address.upper()) or
            ('VALIDATION ERROR' in corrected_address.upper())):
            flags.append({
                'order_id': row.get('order-id', ''),
                'sku': row.get('sku', ''),
                'vendor_name': row.get('vendor_name', ''),
                'flag_type': 'RED',
                'reason': 'Invalid Address',
                'corrected_address': corrected_address
            })
        # Check for critical modifications that should be treated as RED flags
        elif ('MODIFIED' in address_validity and 'STREET_NAME' in address_validity and
              ('INVALID' in corrected_address.upper() or 'CRITICAL' in corrected_address.upper())):
            flags.append({
                'order_id': row.get('order-id', ''),
                'sku': row.get('sku', ''),
                'vendor_name': row.get('vendor_name', ''),
                'flag_type': 'RED', 
                'reason': 'Critical Address Issue',
                'corrected_address': corrected_address
            })
        # All other modifications as YELLOW flags
        elif address_validity == 'MODIFIED' or 'MODIFIED' in address_validity:
            flags.append({
                'order_id': row.get('order-id', ''),
                'sku': row.get('sku', ''),
                'vendor_name': row.get('vendor_name', ''),
                'flag_type': 'YELLOW',
                'reason': 'Modified Address',
                'corrected_address': corrected_address
            })
    
    return flags

def apply_color_formatting_to_sheet(writer, sheet_name, df, all_flags):
    """
    Apply color formatting to Excel sheets based on flag types.
    Yellow for multipack > 1 and other yellow flags, Red for red flags.
    """
    if df.empty:
        logging.info(f"Skipping color formatting for {sheet_name} - empty dataframe")
        return
        
    logging.info(f"Applying color formatting to {sheet_name} sheet with {len(df)} rows")
        
    workbook = writer.book
    worksheet = writer.sheets[sheet_name]
    
    # Create formats
    header_format = workbook.add_format({
        'bold': True,
        'bg_color': '#D7E4BC',
        'border': 1,
        'text_wrap': True
    })
    
    red_format = workbook.add_format({
        'bg_color': '#FFCDD2',
        'border': 1
    })
    
    yellow_format = workbook.add_format({
        'bg_color': '#FFF9C4',
        'border': 1
    })
    
    # Create dictionaries to track which orders have which flags
    red_flag_orders = set()
    yellow_flag_orders = set()
    
    # Process all flags to identify orders
    for flag in all_flags:
        order_id = flag.get('order_id', '')
        flag_type = flag.get('flag_type', '')
        
        if order_id and flag_type == 'RED':
            red_flag_orders.add(order_id)
        elif order_id and flag_type == 'YELLOW':
            yellow_flag_orders.add(order_id)
    
    # Also check for multipack quantities directly in the dataframe
    if 'multipack_qty' in df.columns:
        for idx, row in df.iterrows():
            try:
                multipack_qty = float(row.get('multipack_qty', 1))
                if multipack_qty > 1:
                    order_id = row.get('order-id', '')
                    if order_id:
                        yellow_flag_orders.add(order_id)
            except (ValueError, TypeError):
                continue
    
    # Apply header formatting
    for col_num, column in enumerate(df.columns):
        worksheet.write(0, col_num, column, header_format)
    
    # Apply formatting row by row (data starts from row 1)
    for idx, row in df.iterrows():
        order_id = row.get('order-id', '')
        row_num = idx + 1  # +1 for header row
        
        # Determine row color based on flags (red takes priority)
        if order_id in red_flag_orders:
            # Apply red formatting to entire row
            for col in range(len(df.columns)):
                cell_value = row.iloc[col] if pd.notna(row.iloc[col]) else ''
                worksheet.write(row_num, col, cell_value, red_format)
        elif order_id in yellow_flag_orders:
            # Apply yellow formatting to entire row
            for col in range(len(df.columns)):
                cell_value = row.iloc[col] if pd.notna(row.iloc[col]) else ''
                worksheet.write(row_num, col, cell_value, yellow_format)
    
    # Auto-adjust column widths
    for col_num, column in enumerate(df.columns):
        try:
            # Calculate max width needed
            header_width = len(str(column))
            
            # Check if column exists and has data
            if not df.empty and column in df.columns:
                max_content_width = df[column].astype(str).str.len().max()
                if pd.isna(max_content_width):
                    max_content_width = 0
                column_width = max(header_width, max_content_width)
            else:
                column_width = header_width
            
            # Cap the width to reasonable size (between 8 and 35)
            column_width = max(8, min(column_width + 2, 35))
            worksheet.set_column(col_num, col_num, column_width)
        except Exception:
            # Fallback to default width if calculation fails
            worksheet.set_column(col_num, col_num, 15)
    
    # Log formatting results
    logging.info(f"Color formatting applied to {sheet_name}: {len(red_flag_orders)} red rows, {len(yellow_flag_orders)} yellow rows")

def create_master_summary(label_vendors_orders, non_label_vendors_orders, new_skus_orders, bulk_buy_orders, returns_orders, all_flags, has_actual_bulk_buy_orders, has_actual_returns_orders=False, actual_returns_orders=None):
    """
    Create the MASTER sheet with summary data and flag validations
    """
    # Calculate summary statistics
    total_orders = 0
    label_orders = 0
    non_label_orders = 0
    
    if not label_vendors_orders.empty:
        label_orders = label_vendors_orders['order-id'].nunique()
    if not non_label_vendors_orders.empty:
        non_label_orders = non_label_vendors_orders['order-id'].nunique()
    
    total_orders = label_orders + non_label_orders
    
    # Count new SKUs
    new_sku_count = len(new_skus_orders) if not new_skus_orders.empty else 0
    
    # Count bulk buy orders
    bulk_buy_count = 0
    if has_actual_bulk_buy_orders and 'order-id' in bulk_buy_orders.columns:
        bulk_buy_count = bulk_buy_orders['order-id'].nunique()
    
    # Count returns orders
    returns_count = 0
    if has_actual_returns_orders and actual_returns_orders is not None:
        returns_count = actual_returns_orders['order-id'].nunique()
    
    # Separate flags by type (excluding GREEN flags from count calculation)
    red_flags = [f for f in all_flags if f['flag_type'] == 'RED']
    yellow_flags = [f for f in all_flags if f['flag_type'] == 'YELLOW']
    green_flags = [f for f in all_flags if f['flag_type'] == 'GREEN']
    
    # Calculate green orders count from the green flags
    green_orders_count = len(green_flags)
    
    # Create summary data
    summary_data = {
        'Metric': [
            'Total Number of Orders',
            'Label Orders',
            'Non-Label Orders', 
            'Number of NEW SKUs',
            'Number of BulkBuy Orders',
            'Number of Returns Orders',
            'RED Flag Orders',
            'YELLOW Flag Orders',
            'GREEN Flag Orders'
        ],
        'Count': [
            total_orders,
            label_orders,
            non_label_orders,
            new_sku_count,
            bulk_buy_count,
            returns_count,
            len(set([f['order_id'] for f in red_flags])),
            len(set([f['order_id'] for f in yellow_flags])),
            green_orders_count
        ]
    }
    
    summary_df = pd.DataFrame(summary_data)
    
    # Create flags dataframe
    flags_data = []
    
    # Add RED flags
    for flag in red_flags:
        details = ""
        if flag['reason'] == 'OOS':
            details = f"Ordered: {flag.get('ordered_qty', 'N/A')}, Available: {flag.get('vendor_qty', 'N/A')}"
        elif flag['reason'] == 'Invalid Address':
            details = f"Address Issue: {flag.get('corrected_address', 'N/A')}"
        elif flag['reason'] == 'Critical Address Issue':
            details = f"Critical Address Issue: {flag.get('corrected_address', 'N/A')}"
        elif flag['reason'] == 'Buyer Requested Cancellation':
            details = flag.get('details', 'Order has buyer requested cancellation = True')
        
        flags_data.append({
            'Flag_Type': 'RED',
            'Order_ID': flag['order_id'],
            'SKU': flag['sku'],
            'Vendor_Name': flag['vendor_name'],
            'Reason': flag['reason'],
            'Details': details
        })
    
    # Add YELLOW flags
    for flag in yellow_flags:
        details = ""
        if flag['reason'] == 'Multipack Item':
            details = f"Multipack Qty: {flag.get('multipack_qty', 'N/A')}"
        elif flag['reason'] == 'High Shipping Cost':
            details = f"Shipping Price: ${flag.get('shipping_price', 'N/A')}"
        elif flag['reason'] == 'Special Shipping Type':
            details = f"Shipping Type: {flag.get('shipping_type', 'N/A')}"
        elif flag['reason'] == 'Modified Address':
            details = f"Address Modified: {flag.get('corrected_address', 'N/A')}"
        elif flag['reason'] == 'Replacement Order':
            details = flag.get('details', 'Order is a replacement order = True')
        elif flag['reason'] == 'New SKU':
            details = flag.get('details', 'New SKU requiring attention')
        elif flag['reason'] == 'Bulk Buy Item':
            details = flag.get('details', 'Bulk buy order requiring attention')
        elif flag['reason'] == 'Returns Item':
            details = flag.get('details', 'Returns order requiring attention')
        
        flags_data.append({
            'Flag_Type': 'YELLOW',
            'Order_ID': flag['order_id'],
            'SKU': flag['sku'],
            'Vendor_Name': flag['vendor_name'],
            'Reason': flag['reason'],
            'Details': details
        })
    
    # Add GREEN flags for all orders that passed validations
    green_flags = [f for f in all_flags if f['flag_type'] == 'GREEN']
    for flag in green_flags:
        flags_data.append({
            'Flag_Type': 'GREEN',
            'Order_ID': flag['order_id'],
            'SKU': flag['sku'],
            'Vendor_Name': flag['vendor_name'],
            'Reason': flag['reason'],
            'Details': flag.get('details', 'Order passed all validations')
        })
    
    flags_df = pd.DataFrame(flags_data) if flags_data else pd.DataFrame({
        'Flag_Type': ['No Flags'],
        'Order_ID': ['N/A'],
        'SKU': ['N/A'],
        'Vendor_Name': ['N/A'],
        'Reason': ['N/A'],
        'Details': ['No validation flags generated']
    })
    
    return summary_df, flags_df

# ===== GOOGLE SHEETS DOWNLOAD =====
def download_google_sheet_as_excel(sheet_url, output_path, max_retries=3):
    """
    Download Google Sheet as Excel file and save to specified path
    
    Args:
        sheet_url (str): Google Sheets sharing URL
        output_path (str): Local path to save the Excel file
        max_retries (int): Maximum number of retry attempts
    
    Returns:
        bool: True if successful, False otherwise
    """
    # Convert sharing URL to export URL
    if '/edit' in sheet_url:
        # Extract the sheet ID from the URL
        sheet_id = sheet_url.split('/d/')[1].split('/')[0]
        # Create export URL for Excel format
        export_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=xlsx"
    else:
        logging.error("Invalid Google Sheets URL format")
        return False
    
    for attempt in range(max_retries):
        try:
            logging.info(f"Attempting to download Google Sheet (attempt {attempt + 1}/{max_retries})...")
            
            # Download the file
            response = requests.get(export_url, timeout=30)
            response.raise_for_status()  # Raises an exception for bad status codes
            
            # Create directory if it doesn't exist
            os.makedirs(os.path.dirname(output_path), exist_ok=True)
            
            # Save the new file
            with open(output_path, 'wb') as f:
                f.write(response.content)
            
            # Verify the file was downloaded correctly
            if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                logging.info(f"Successfully downloaded Google Sheet to: {output_path}")
                file_size = os.path.getsize(output_path)
                logging.info(f"File size: {file_size:,} bytes")
                
                # Try to read the file to ensure it's valid
                try:
                    test_df = pd.read_excel(output_path, nrows=1)
                    logging.info(f"File validation successful. Columns: {list(test_df.columns)}")
                    
                    # Send success notification to Discord
                    success_message = f"✅ **eBay Returns Dashboard Updated**\n" \
                                    f"**File:** Returns-Dashboard.xlsx\n" \
                                    f"**Size:** {file_size:,} bytes\n" \
                                    f"**Status:** Successfully downloaded and validated"
                    send_to_discord(success_message, title="Google Sheet Download Success", color=0x00FF00)
                    
                    return True
                    
                except Exception as e:
                    logging.error(f"Downloaded file appears to be corrupted: {e}")
                    if os.path.exists(output_path):
                        os.remove(output_path)
                    continue
            else:
                logging.error("Downloaded file is empty or doesn't exist")
                continue
                
        except requests.exceptions.RequestException as e:
            logging.error(f"Network error downloading Google Sheet (attempt {attempt + 1}): {e}")
            if attempt < max_retries - 1:
                time.sleep(5)  # Wait 5 seconds before retry
                continue
        except Exception as e:
            logging.error(f"Unexpected error downloading Google Sheet (attempt {attempt + 1}): {e}")
            if attempt < max_retries - 1:
                time.sleep(5)
                continue
    
    # All attempts failed
    error_message = f"❌ **Failed to Download eBay Returns Dashboard**\n" \
                   f"**Attempts:** {max_retries}\n" \
                   f"**URL:** {sheet_url}\n" \
                   f"**Status:** All download attempts failed"
    send_to_discord(error_message, title="Google Sheet Download Failed", color=0xFF0000)
    logging.error(f"Failed to download Google Sheet after {max_retries} attempts")
    return False

# Define paths
base_path = r'/home/container/'
upload_path = os.path.join(base_path, 'Upload')
output_path = os.path.join(base_path, 'Output')
OLD_path = os.path.join(base_path, 'OLD_DATA')
Bulk_buy = os.path.join(base_path, 'Bulkbuy')
returns = os.path.join(base_path, 'Returns')

# Paths for master sheets
old_master_sheet_path = os.path.join(OLD_path, 'Backup of 3rd-Party-Orders-Mastersheet 2025.xlsx')
new_master_sheet_path = os.path.join(upload_path, '3rd-Party-Orders-Mastersheet.xlsx')

# Load the Old and New Master sheets
def load_excel_sheets(file_path):
    try:
        excel_file = pd.ExcelFile(file_path)
        sheets = {sheet_name: excel_file.parse(sheet_name) for sheet_name in excel_file.sheet_names}
        for sheet in sheets.values():
            sheet.columns = sheet.columns.str.strip().str.lower().str.replace(' ', '_')
        return sheets
    except FileNotFoundError as e:
        logging.error(f"Error: {e}")
        sys.exit()

logging.info("Loading old and new master sheets...")
old_master_sheets = load_excel_sheets(old_master_sheet_path)
new_master_sheets = load_excel_sheets(new_master_sheet_path)

# Load 'Overall vendors' sheet
logging.info("Loading 'Overall vendors' sheet from new master sheet...")
overall_vendors_df = new_master_sheets.get('Overall vendors')
if overall_vendors_df is None:
    logging.error("'Overall vendors' sheet not found in new master sheet.")
    sys.exit()

# Clean column names
overall_vendors_df.columns = overall_vendors_df.columns.str.strip().str.lower().str.replace(' ', '_')

# Find the eBay feed file (name contains "eBay-OrdersReport")
logging.info("Searching for eBay feed file (name contains 'eBay-OrdersReport') in the Upload folder...")
csv_files = [f for f in os.listdir(upload_path) if f.endswith('.csv') and 'eBay-OrdersReport' in f]

if not csv_files:
    logging.error("Error: No eBay feed file (name contains 'eBay-OrdersReport') found in the Upload folder.")
    sys.exit()

unshipped_orders_path = os.path.join(upload_path, csv_files[0])
logging.info(f"Found eBay feed file: {csv_files[0]}")

# Load unshipped orders from CSV file directly
logging.info("Loading unshipped orders CSV file...")
unshipped_orders = pd.read_csv(unshipped_orders_path, header=1)  # Use header=1 to skip empty first row

# Check and drop empty first column
if len(unshipped_orders.columns) > 0 and unshipped_orders.columns[0].strip() == '':
    logging.info("Dropping empty first column...")
    unshipped_orders.drop(unshipped_orders.columns[0], axis=1, inplace=True)

# Strip whitespace from column names
unshipped_orders.columns = unshipped_orders.columns.str.strip()

# Log the columns after stripping whitespace
logging.info(f"Columns after stripping whitespace: {unshipped_orders.columns.tolist()}")

# Rename columns to match the script's expectations
# Check if 'Custom Label' exists before renaming
if 'Custom Label' in unshipped_orders.columns:
    unshipped_orders.rename(columns={'Order Number': 'order-id', 'Custom Label': 'sku'}, inplace=True)
else:
    logging.error("Column 'Custom Label' not found in unshipped_orders. Cannot rename to 'sku'.")
    send_to_discord("Column 'Custom Label' not found in unshipped_orders. Cannot rename to 'sku'.", title="Data Error", color=0xFF0000)
    sys.exit()

# Log the columns after renaming
logging.info(f"Columns after renaming: {unshipped_orders.columns.tolist()}")  # Debugging: Verify renaming

# Check if 'sku' column exists after renaming
if 'sku' not in unshipped_orders.columns:
    logging.error("Column 'sku' not found in unshipped_orders after renaming.")
    send_to_discord("Column 'sku' not found in unshipped_orders after renaming.", title="Data Error", color=0xFF0000)
    sys.exit()

# Convert empty strings to NaN
unshipped_orders.replace('', np.nan, inplace=True)

# Define the columns to consolidate (address and additional buyer/shipping info)
address_columns = [
    'Buyer Address 1', 'Buyer Address 2', 'Buyer City', 'Buyer State', 'Buyer Zip', 'Buyer Country',
    'Ship To Address 1', 'Ship To Address 2', 'Ship To City', 'Ship To State', 'Ship To Zip', 'Ship To Country'
]

additional_columns = [
    'Buyer Name', 'Buyer Email', 'Buyer Note', 'Ship To Name', 'Ship To Phone'
]

consolidate_columns = address_columns + additional_columns

# Consolidate information within each order group.
# Avoid groupby().apply() because pandas 3.x excludes grouping columns by default,
# which drops 'order-id' and causes KeyError on Pterodactyl server.
existing_consolidate_columns = [c for c in consolidate_columns if c in unshipped_orders.columns]
if existing_consolidate_columns and 'order-id' in unshipped_orders.columns and not unshipped_orders.empty:
    logging.info(f"Consolidating address data for {len(existing_consolidate_columns)} columns across order groups...")
    
    # Get first row values for each order-id group
    first_by_order = unshipped_orders.groupby('order-id', sort=False)[existing_consolidate_columns].first()

    # Log orders where the first row has no info in consolidate columns
    try:
        no_info_mask = ~first_by_order.notna().any(axis=1)
        if no_info_mask.any():
            missing_orders = first_by_order.index[no_info_mask].tolist()
            preview = ', '.join(map(str, missing_orders[:5]))
            suffix = '...' if len(missing_orders) > 5 else ''
            logging.warning(f"No information found for order(s): {preview}{suffix}")
    except Exception:
        pass

    # Map first row values to all rows with the same order-id
    for col in existing_consolidate_columns:
        unshipped_orders[col] = unshipped_orders['order-id'].map(first_by_order[col])
    
    logging.info("Address consolidation completed successfully.")

# Initialize removed orders DataFrame
removed_orders = pd.DataFrame()

# Remove rows where 'sku' contains 'RET' or 'INV' and store them separately
if 'sku' in unshipped_orders.columns:
    logging.info("Removing rows with 'RET' or 'INV' in SKU...")
    
    # Store removed orders
    removed_orders = unshipped_orders[unshipped_orders['sku'].str.contains('RET|INV', na=False)].copy()
    removed_orders['removal_reason'] = 'RET/INV SKU'
    
    # Keep only valid orders
    unshipped_orders = unshipped_orders[~unshipped_orders['sku'].str.contains('RET|INV', na=False)]
    logging.info(f"Unshipped orders shape after removing RET/INV: {unshipped_orders.shape}")
else:
    logging.error("Column 'sku' not found in unshipped_orders after renaming.")

# Extract vendor names based on SKU Prefix
logging.info("Extracting vendor names from SKUs...")
unshipped_orders['vendor_name'] = unshipped_orders['sku'].str.split('-').str[0].fillna('Unknown')

# Remove 'Unknown Vendors'
logging.info("Filtering out 'Unknown Vendors'...")
unshipped_orders = unshipped_orders[unshipped_orders['vendor_name'] != 'Unknown']
logging.info(f"Unshipped orders shape after filtering unknown vendors: {unshipped_orders.shape}")

# Preload existing SKUs for faster lookup
def preload_skus(master_sheets):
    skus = {}
    for sheet_name, df in master_sheets.items():
        if 'sku' in df.columns:
            skus[sheet_name] = set(df['sku'].dropna().astype(str).unique())
    return skus

# Function to fetch SKU details via Eseller API with retries and timeout
def fetch_sku_details(skus, max_retries=3, timeout=30):
    # Eseller API configuration
    host = "https://eseller360.com/api/productdetails"
    headers = {
        "Content-Type": "application/json"
    }
    # Prepare the request payload
    payload = {
        "sku": skus,
        "fetch_data": [],
        "mp_name": "eBay"  # Changed to eBay
    }
    for attempt in range(max_retries):
        try:
            response = requests.post(host, json=payload, headers=headers, timeout=timeout)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.Timeout:
            logging.warning(f"API request timed out (attempt {attempt + 1}/{max_retries})")
        except requests.exceptions.RequestException as e:
            logging.error(f"API request failed: {e} (attempt {attempt + 1}/{max_retries})")
            if attempt == max_retries - 1:
                send_to_discord(f"Failed to fetch SKU details after {max_retries} attempts: {e}", title="SKU Details Error", color=0xFF0000)
            time.sleep(2)  # Wait before retrying
    return None


# ===== CHANNELSYNC INTEGRATION =====
def load_channelsync_vendors(sheet_url, max_retries=3):
    """Load ChannelSync vendor prefixes from Google Sheets column C (Prefix)."""
    if '/edit' in sheet_url:
        sheet_id = sheet_url.split('/d/')[1].split('/')[0]
        export_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=xlsx"
    else:
        logging.error("Invalid ChannelSync vendors Google Sheets URL format")
        return set()

    for attempt in range(max_retries):
        try:
            logging.info(
                f"Attempting to download ChannelSync vendors list (attempt {attempt + 1}/{max_retries})..."
            )
            response = requests.get(export_url, timeout=30)
            response.raise_for_status()

            excel_data = BytesIO(response.content)
            df = pd.read_excel(excel_data)

            if len(df.columns) > 2:
                vendor_prefixes = set(df.iloc[:, 2].dropna().astype(str).str.strip())
                logging.info(f"Loaded {len(vendor_prefixes)} ChannelSync vendor prefixes")
                return vendor_prefixes
            elif len(df.columns) > 1:
                vendor_prefixes = set(df.iloc[:, 1].dropna().astype(str).str.strip())
                logging.info(f"Loaded {len(vendor_prefixes)} ChannelSync vendor prefixes")
                return vendor_prefixes

            logging.error("ChannelSync vendors sheet does not have column C (or B)")
            return set()
        except requests.exceptions.RequestException as e:
            logging.error(f"Network error downloading ChannelSync vendors (attempt {attempt + 1}): {e}")
            time.sleep(5)
        except Exception as e:
            logging.error(f"Unexpected error downloading ChannelSync vendors (attempt {attempt + 1}): {e}")
            time.sleep(5)

    send_to_discord(
        f"Failed to load ChannelSync vendors list after {max_retries} attempts",
        title="ChannelSync Vendor Load Failed",
        color=0xFF0000,
    )
    return set()


def fetch_channelsync_sku_details(skus, max_retries=3, timeout=30):
    """Fetch SKU details from ChannelSync API."""
    host = "https://channelsyncai.com/apis/get_sku_dtl"
    headers = {"Content-Type": "application/json"}

    token = os.environ.get("CHANNELSYNC_TOKEN", "AH2Ejtc88ZHJ-2aYBQWzHwvp6l0JsCHgxVt8s91A")
    portal_id = os.environ.get("CHANNELSYNC_PORTAL_ID", "eBay_US")

    payload = {
        "token": token,
        "portal_id": portal_id,
        "sku": skus,
        "page": 1,
        "limit": 50,
    }

    for attempt in range(max_retries):
        try:
            response = requests.post(host, json=payload, headers=headers, timeout=timeout)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.RequestException as e:
            logging.warning(
                f"ChannelSync API request failed: {e} (attempt {attempt + 1}/{max_retries})"
            )
            time.sleep(2)

    send_to_discord(
        f"Failed to fetch ChannelSync SKU details after {max_retries} attempts",
        title="ChannelSync SKU Details Error",
        color=0xFF0000,
    )
    return None


def _parse_channelsync_result_numbers(result_text):
    parsed = {}
    if not result_text:
        return parsed
    try:
        parts = str(result_text).split('^')
        for part in parts:
            if '~' not in part:
                continue
            key, value = part.split('~', 1)
            key = key.strip()
            value = value.strip()
            try:
                parsed[key] = float(value)
            except Exception:
                continue
    except Exception:
        return {}
    return parsed


def normalize_channelsync_response(channelsync_data):
    """Convert ChannelSync response to a list of dicts compatible with the Eseller merge logic."""
    normalized_data = []
    if not channelsync_data or not isinstance(channelsync_data, dict):
        return normalized_data

    data = channelsync_data.get("data") or []
    if not isinstance(data, list):
        return normalized_data

    for item in data:
        if not isinstance(item, dict):
            continue

        result_numbers = _parse_channelsync_result_numbers(item.get("result"))

        normalized_item = {
            "sku": item.get("amber_sku", ""),
            "vendor_sku": item.get("vendor_sku", ""),
            "prefix": item.get("prefix", ""),
            "keyfield": item.get("vendor_sku", ""),
            "sku_status": item.get("sku_status", ""),
            "our_cost_price": item.get("cost_price", 0),
            "cost_price": item.get("cost_price", 0),
            "discount": item.get("discount_price", 0),
            "handling": item.get("handling_charge", 0),
            "credit_card_charge": item.get("credit_card_charge", 0),
            "other_charge": item.get("other_charge", 0),
            "floor_percentage": item.get("floor_percentage", 0),
            "ceiling_percentage": item.get("ceiling_percentage", 0),
            "map_price": item.get("map_price", 0),
            "brand_map_price": item.get("brand_map_price", 0),
            "promotion_price": item.get("promotion_price"),
            "promotion_startdate": item.get("promotion_st_dt"),
            "promotion_enddate": item.get("promotion_ed_dt"),
            "map": item.get("is_map", "No"),
            "brand": item.get("brand", ""),
            "red_alert": item.get("red_alert", "No"),
            "shipping_price": item.get("shipping_price", 0),
            "commission": item.get("commission", 0),
            "profit": item.get("profit", 0),
            "shipping_type": item.get("shipping_carrier", ""),
            "vendor_qty": item.get("vendor_qty", 0),
            "multipack_qty": item.get("multi_pack_qty", 1),
            "upc": item.get("upc", ""),
            "vendor_Title": item.get("vendor_Title", ""),
            "shipping_weight": item.get("shipping_weight", 0),
            "shipping_weight_unit": item.get("shipping_weight_unit", ""),
            "shipping_width": item.get("shipping_width", 0),
            "shipping_height": item.get("shipping_height", 0),
            "shipping_length": item.get("shipping_length", 0),
            "shipping_width_unit": item.get("Shipping_dim_unit", ""),
            "shipping_height_unit": item.get("Shipping_dim_unit", ""),
            "shipping_length_unit": item.get("Shipping_dim_unit", ""),
            "item_weight": item.get("Product_weight", 0),
            "item_weight_unit": item.get("Product_weight_unit", ""),
            "item_length": item.get("Product_length", 0),
            "item_height": item.get("Product_Height", 0),
            "item_width": item.get("Product_width", 0),
            "item_length_unit": item.get("Product_dim_unit", ""),
            "item_height_unit": item.get("Product_dim_unit", ""),
            "item_width_unit": item.get("Product_dim_unit", ""),
            "address": item.get("address", ""),
            "city": item.get("city", ""),
            "state": item.get("state", ""),
            "pincode": item.get("pincode", ""),
            "country": item.get("country", ""),
            "total_charge": result_numbers.get("Total-Charge", 0),
            "be_price": result_numbers.get("Be-Price", 0),
            "floor_price": result_numbers.get("Floor-Price", 0),
        }

        normalized_data.append(normalized_item)

    return normalized_data

if __name__ == '__main__':
    # Log process start  
    logging.info("Starting the eBay unshipped orders process...")
    
    logging.info("Preloading SKUs from master sheets...")
    old_skus = preload_skus(old_master_sheets)
    new_skus = preload_skus(new_master_sheets)

    # Load eBay SKUs from both old and new master sheets
    ebay_skus = set()

    # Specify the sheet names and columns
    label_sheet_name = 'Label Vendors'
    non_label_sheet_name = 'Non-Label Vendors'
    sku_col = 'sku'  # Column name for SKU in the sheets
    mkp_col = 'marketplaces'  # Column name for marketplace in the sheets
    target_mkps = ['eBay_Blocker', 'eBay_AWW']  # Check for both eBay and eBay_AWW

    # Function to load SKUs from a sheet
    def load_skus_from_sheet(sheet_df, sku_col, mkp_col, target_mkps):
        if sku_col in sheet_df.columns and mkp_col in sheet_df.columns:
            mkp_df = sheet_df[sheet_df[mkp_col].str.lower().isin([mkp.lower() for mkp in target_mkps])]
            return set(mkp_df[sku_col].dropna().astype(str).str.lower().str.strip().unique())
        else:
            logging.warning(f"Columns '{sku_col}' or '{mkp_col}' not found. Skipping SKU check for this sheet.")
            return set()

    # Process sheets from new master sheet
    if label_sheet_name in new_master_sheets:
        sheet_df = new_master_sheets[label_sheet_name]
        ebay_skus.update(load_skus_from_sheet(sheet_df, sku_col, mkp_col, target_mkps))
    else:
        logging.warning(f"Sheet '{label_sheet_name}' not found in new master sheet.")

    if non_label_sheet_name in new_master_sheets:
        sheet_df = new_master_sheets[non_label_sheet_name]
        ebay_skus.update(load_skus_from_sheet(sheet_df, sku_col, mkp_col, target_mkps))
    else:
        logging.warning(f"Sheet '{non_label_sheet_name}' not found in new master sheet.")

    # Process sheets from old master sheet
    if label_sheet_name in old_master_sheets:
        sheet_df = old_master_sheets[label_sheet_name]
        ebay_skus.update(load_skus_from_sheet(sheet_df, sku_col, mkp_col, target_mkps))
    else:
        logging.warning(f"Sheet '{label_sheet_name}' not found in old master sheet.")

    if non_label_sheet_name in old_master_sheets:
        sheet_df = old_master_sheets[non_label_sheet_name]
        ebay_skus.update(load_skus_from_sheet(sheet_df, sku_col, mkp_col, target_mkps))
    else:
        logging.warning(f"Sheet '{non_label_sheet_name}' not found in old master sheet.")

    logging.info(f"Loaded {len(ebay_skus)} eBay SKUs from both master sheets.")

    # Define processing function for each vendor
    def process_vendor(vendor_name):
        logging.info(f"Processing vendor: {vendor_name}")
        vendor_orders = unshipped_orders[unshipped_orders['vendor_name'] == vendor_name]

        # Check if vendor_orders is empty
        if vendor_orders.empty:
            logging.warning(f"No orders found for vendor: {vendor_name}")
            return pd.DataFrame(), 'Unknown'

        # Determine label type
        vendor_info = overall_vendors_df[overall_vendors_df['prefix'] == vendor_name]
        label_type = vendor_info['label'].values[0] if not vendor_info.empty else 'Unknown'

        # Remove duplicates
        if label_type in old_master_sheets:
            old_orders = old_master_sheets[label_type]['order_id'].astype(str)
            vendor_orders = vendor_orders[~vendor_orders['order-id'].astype(str).isin(old_orders)]
        if label_type in new_master_sheets:
            new_orders = new_master_sheets[label_type]['order_id'].astype(str)
            vendor_orders = vendor_orders[~vendor_orders['order-id'].astype(str).isin(new_orders)]

        # Add new_sku column (default to False)
        vendor_orders = vendor_orders.copy()  # Avoid SettingWithCopyWarning
        vendor_orders['new_sku'] = False  # Initialize with False
        if label_type != 'Unknown':
            # Check against eBay SKUs from both master sheets
            vendor_orders['sku_normalized'] = vendor_orders['sku'].str.lower().str.strip()
            vendor_orders['new_sku'] = ~vendor_orders['sku_normalized'].isin(ebay_skus)
            vendor_orders = vendor_orders.drop(columns=['sku_normalized'])

        return vendor_orders, label_type
    
    # Process vendors in parallel
    logging.info("Starting parallel processing for vendors...")
    vendor_names = unshipped_orders['vendor_name'].unique()

    # Process vendors sequentially to avoid multiprocessing issues on Windows
    results = []
    for vendor_name in vendor_names:
        result = process_vendor(vendor_name)
        results.append(result)

    # Combine results
    label_vendors_orders = pd.DataFrame()
    non_label_vendors_orders = pd.DataFrame()
    unknown_vendors_orders = pd.DataFrame()
    new_skus_orders = pd.DataFrame()

    for vendor_orders, label_type in results:
        if not vendor_orders.empty:
            if label_type == 'Label Vendors':
                label_vendors_orders = pd.concat([label_vendors_orders, vendor_orders], ignore_index=True)
            elif label_type == 'Non-Label Vendors':
                non_label_vendors_orders = pd.concat([non_label_vendors_orders, vendor_orders], ignore_index=True)
            else:
                unknown_vendors_orders = pd.concat([unknown_vendors_orders, vendor_orders], ignore_index=True)
            if 'new_sku' in vendor_orders.columns:
                new_skus_orders = pd.concat([new_skus_orders, vendor_orders[vendor_orders['new_sku']]], ignore_index=True)

    # Safely calculate order counts
    label_vendors_count = label_vendors_orders['order-id'].nunique() if not label_vendors_orders.empty else 0
    non_label_vendors_count = non_label_vendors_orders['order-id'].nunique() if not non_label_vendors_orders.empty else 0
    total_order_count = label_vendors_count + non_label_vendors_count

    # Generate Vendor Order Counts
    logging.info("Generating vendor order counts...")
    all_processed_orders = pd.concat([label_vendors_orders, non_label_vendors_orders], ignore_index=True)

    # ===== FEDEX ADDRESS VALIDATION =====
    # Apply FedEx address validation to label and non-label vendors
    logging.info("Starting FedEx address validation for eBay orders...")

    if not label_vendors_orders.empty:
        logging.info("Validating addresses for Label Vendors...")
        label_vendors_orders = enhance_ebay_with_address_validation(label_vendors_orders)

    if not non_label_vendors_orders.empty:
        logging.info("Validating addresses for Non-Label Vendors...")
        non_label_vendors_orders = enhance_ebay_with_address_validation(non_label_vendors_orders)

    # Update all_processed_orders after validation
    all_processed_orders = pd.concat([label_vendors_orders, non_label_vendors_orders], ignore_index=True)

    # Check if all_processed_orders is empty or missing 'vendor_name' column
    if all_processed_orders.empty:
        logging.warning("No processed orders found. Vendor order counts will be empty.")
        vendor_order_counts = pd.DataFrame(columns=['Vendor', 'Order Count'])
    elif 'vendor_name' not in all_processed_orders.columns:
        logging.error("Column 'vendor_name' not found in processed orders. Skipping vendor order counts.")
        send_to_discord("Column 'vendor_name' not found in processed orders.", title="Data Error", color=0xFF0000)
        vendor_order_counts = pd.DataFrame(columns=['Vendor', 'Order Count'])
    else:
        vendor_order_counts = all_processed_orders.groupby('vendor_name')['order-id'].nunique().reset_index()
        vendor_order_counts.columns = ['Vendor', 'Order Count']

    # Generate SKU counts, excluding unknown vendors
    logging.info("Generating SKU counts, excluding unknown vendors...")
    if all_processed_orders.empty:
        sku_counts_df = pd.DataFrame(columns=['SKU', 'Unshipped Orders'])
    else:
        sku_counts_df = all_processed_orders['sku'].value_counts().reset_index()
        sku_counts_df.columns = ['SKU', 'Unshipped Orders']

    # Load bulk buy SKUs from Excel
    bulk_buy_skus = set()
    try:
        bulk_buy_path = os.path.join(Bulk_buy, 'AMBR-WH Master File 2025.xlsx')  # Update this path
        bulk_buy_df = pd.read_excel(bulk_buy_path)
        # Assuming SKUs are in column C (3rd column, index 2)
        bulk_buy_skus = set(bulk_buy_df.iloc[:, 2].dropna().astype(str))
        logging.info(f"Loaded {len(bulk_buy_skus)} bulk buy SKUs")
    except FileNotFoundError:
        logging.warning("Bulk buy Excel not found. Skipping bulk buy check.")
        send_to_discord("Bulk buy Excel not found. Skipping bulk buy check.", title="Bulk Buy Warning", color=0xFFFF00)
    except IndexError:
        logging.error("Bulk buy Excel missing column C")
        send_to_discord("Bulk buy Excel missing column C", title="Bulk Buy Error", color=0xFF0000)
    except Exception as e:
        logging.error(f"Error loading bulk buy SKUs: {e}")
        send_to_discord(f"Error loading bulk buy SKUs: {e}", title="Bulk Buy Error", color=0xFF0000)

    # Identify bulk buy orders
    if bulk_buy_skus:  # Check if the set is not empty
        if not all_processed_orders.empty and 'sku' in all_processed_orders.columns:
            bulk_buy_orders = all_processed_orders[all_processed_orders['sku'].isin(bulk_buy_skus)].copy()
        else:
            logging.info("No processed orders or 'sku' column missing. Bulk buy orders will be empty.")
            bulk_buy_orders = pd.DataFrame({'Result': ['No Orders Found']})
    else:
        bulk_buy_orders = pd.DataFrame({'Result': ['No Bulk Buy SKUs Loaded']})

    # Initialize flags list (will be populated after SKU details are fetched)
    all_flags = []

    # ===== RETURNS PROCESSING =====
    # Download latest Returns Dashboard from Google Sheets
    returns_path = os.path.join(returns, 'Returns-Dashboard.xlsx')
    google_sheet_url = "https://docs.google.com/spreadsheets/d/1Q6jvXpjITgbWhDEfRHrb2e09H9syVv-W1x8kuqR05Ys/edit?usp=sharing"
    
    logging.info("Downloading latest eBay Returns Dashboard from Google Sheets...")
    download_success = download_google_sheet_as_excel(google_sheet_url, returns_path)
    
    if not download_success:
        logging.warning("Failed to download Google Sheet. Will attempt to use existing local file if available.")
        if not os.path.exists(returns_path):
            logging.error("No local returns file exists and download failed. Skipping returns processing.")
            send_to_discord("⚠️ **eBay Returns Processing Skipped**\nReason: Google Sheet download failed and no local file exists", 
                           title="Returns Warning", color=0xFFFF00)
    else:
        logging.info("Successfully updated eBay Returns Dashboard from Google Sheets")
    
    # Load returns SKUs from Excel
    returns_sku_prefixes = set()
    returns_sku_mapping = {}  # Initialize mapping dictionary
    returns_orders = pd.DataFrame()
    
    try:
        returns_df = pd.read_excel(returns_path, sheet_name='RETURNS DASHBOARD')
        logging.info(f"Loaded eBay returns RETURNS DASHBOARD sheet with shape: {returns_df.shape}")
        logging.info(f"eBay Returns RETURNS DASHBOARD columns: {returns_df.columns.tolist()}")
        
        # Filter for Condition='New', SOLD='NO', and Available Quantity >= 1
        # Column D (index 3) = SKU, Column I (index 8) = Condition, Column J (index 9) = SOLD, Column K (index 10) = Available Quantity
        if len(returns_df.columns) > 10:
            # Filter for 'New' condition, 'NO' sold status, and Available Quantity >= 1
            filtered_returns = returns_df[
                (returns_df.iloc[:, 8].astype(str).str.upper() == 'NEW') & 
                (returns_df.iloc[:, 9].astype(str).str.upper() == 'NO') &
                (pd.to_numeric(returns_df.iloc[:, 10], errors='coerce') >= 1)  # Column K >= 1
            ]
            
            # Extract SKU prefixes from Column D and store additional info
            if len(filtered_returns) > 0:
                sku_column = filtered_returns.iloc[:, 3].dropna().astype(str)
                # Extract prefix before first dash and any suffix (like -ret, -ob)
                for idx, sku in enumerate(sku_column):
                    row_index = filtered_returns.index[idx]
                    # Extract the base SKU - for returns, use full SKU without suffix (like -ret, -ob)
                    if '-' in sku:
                        # Remove common returns suffixes: -ret-ob, -ret, -ob
                        base_sku = sku
                        common_returns_suffixes = ['-ret-ob', '-ret', '-ob']  # Order matters - check longest first
                        for suffix in common_returns_suffixes:
                            if base_sku.lower().endswith(suffix):
                                base_sku = base_sku[:-len(suffix)]
                                break
                        
                        returns_sku_prefixes.add(base_sku)
                        returns_sku_mapping[base_sku] = {
                                'original_sku': sku,
                                'excel_row': row_index + 2,  # +2 for Excel row numbering (header + 0-based index)
                                'condition': filtered_returns.iloc[idx, 8] if len(filtered_returns.columns) > 8 else 'N/A',
                                'sold_status': filtered_returns.iloc[idx, 9] if len(filtered_returns.columns) > 9 else 'N/A',
                                'available_qty': filtered_returns.iloc[idx, 10] if len(filtered_returns.columns) > 10 else 'N/A'
                            }
                    else:
                        returns_sku_prefixes.add(sku)
                        returns_sku_mapping[sku] = {
                            'original_sku': sku,
                            'excel_row': row_index + 2,
                            'condition': filtered_returns.iloc[idx, 8] if len(filtered_returns.columns) > 8 else 'N/A',
                            'sold_status': filtered_returns.iloc[idx, 9] if len(filtered_returns.columns) > 9 else 'N/A',
                            'available_qty': filtered_returns.iloc[idx, 10] if len(filtered_returns.columns) > 10 else 'N/A'
                        }
                        
                logging.info(f"Loaded {len(returns_sku_prefixes)} eBay returns SKU prefixes from filtered data (Condition='New', SOLD='NO', Qty>=1)")
                logging.info(f"Sample eBay returns SKU prefixes: {list(returns_sku_prefixes)[:10]}")
                send_to_discord(f"Found {len(returns_sku_prefixes)} eBay returns SKU prefixes from RETURNS DASHBOARD sheet with all criteria met")
            else:
                logging.warning("No eBay returns data found matching criteria (Condition='New', SOLD='NO', Available Qty>=1)")
                send_to_discord("No eBay returns items found matching all criteria")
        else:
            logging.error("eBay Returns Excel missing required columns (need at least 11 columns for Available Qty in Column K)")
            send_to_discord("eBay Returns Excel missing required columns for Available Qty check")
            
    except FileNotFoundError:
        logging.warning("eBay Returns Excel not found. Skipping returns check.")
        send_to_discord("eBay Returns Excel not found. Skipping returns check.", title="eBay Returns Warning", color=0xFFFF00)
    except Exception as e:
        logging.error(f"Error loading eBay returns SKUs: {e}")
        send_to_discord(f"Error loading eBay returns SKUs: {e}", title="eBay Returns Error", color=0xFF0000)
    
    # Identify returns orders by matching SKU prefixes
    if returns_sku_prefixes:
        # Create a function to check if an unshipped SKU matches any returns SKU prefix
        def matches_returns_sku(unshipped_sku):
            if pd.isna(unshipped_sku):
                return False
            sku_str = str(unshipped_sku)
            
            # Check for exact match with returns SKUs (which have suffixes removed)
            if sku_str in returns_sku_prefixes:
                logging.debug(f"EXACT MATCH: Unshipped SKU '{sku_str}' found in returns prefixes")
                return True
                
            # No match found
            return False
        
        # Filter orders that match returns SKU prefixes
        if not all_processed_orders.empty:
            returns_mask = all_processed_orders['sku'].apply(matches_returns_sku)
            returns_orders = all_processed_orders[returns_mask]
            
            if not returns_orders.empty:
                # Add returns information columns
                returns_orders = returns_orders.copy()
                returns_orders['returns_sheet_original_sku'] = returns_orders['sku'].apply(
                    lambda x: returns_sku_mapping.get(str(x), {}).get('original_sku', 'N/A')
                )
                returns_orders['returns_sheet_excel_row'] = returns_orders['sku'].apply(
                    lambda x: returns_sku_mapping.get(str(x), {}).get('excel_row', 'N/A')
                )
                returns_orders['returns_sheet_condition'] = returns_orders['sku'].apply(
                    lambda x: returns_sku_mapping.get(str(x), {}).get('condition', 'N/A')
                )
                returns_orders['returns_sheet_sold_status'] = returns_orders['sku'].apply(
                    lambda x: returns_sku_mapping.get(str(x), {}).get('sold_status', 'N/A')
                )
                returns_orders['returns_sheet_available_qty'] = returns_orders['sku'].apply(
                    lambda x: returns_sku_mapping.get(str(x), {}).get('available_qty', 'N/A')
                )
                
                logging.info(f"Found {len(returns_orders)} eBay orders matching returns SKUs")
                send_to_discord(f"Found {len(returns_orders)} eBay orders matching returns SKUs")
            else:
                logging.info("No eBay orders found matching returns SKUs")
                returns_orders = pd.DataFrame({'Result': ['No Returns Orders Found']})
        else:
            logging.warning("No processed orders available for returns matching")
            returns_orders = pd.DataFrame({'Result': ['No Processed Orders Available']})
    else:
        logging.info("No returns SKU prefixes loaded, skipping returns matching")
        returns_orders = pd.DataFrame({'Result': ['No Returns SKUs Loaded']})

    # ===== FETCH SKU DETAILS FROM API (ChannelSync + Eseller) =====
    all_processed_orders = pd.concat([label_vendors_orders, non_label_vendors_orders], ignore_index=True)
    unique_skus = all_processed_orders['sku'].unique().tolist() if not all_processed_orders.empty else []

    channelsync_sheet_url = "https://docs.google.com/spreadsheets/d/1Z3xocgjmkL3Vp1_-pw2I0fa8N1OCEE4mNhfoLTIV3HI/edit?usp=sharing"
    logging.info("Loading ChannelSync vendor prefixes...")
    channelsync_vendors = load_channelsync_vendors(channelsync_sheet_url)

    channelsync_skus = []
    eseller_skus = []
    for sku in unique_skus:
        vendor_prefix = str(sku).split('-')[0] if '-' in str(sku) else ''
        if vendor_prefix in channelsync_vendors:
            channelsync_skus.append(sku)
        else:
            eseller_skus.append(sku)

    logging.info(
        f"Total SKUs: {len(unique_skus)} | ChannelSync: {len(channelsync_skus)} | Eseller: {len(eseller_skus)}"
    )

    sku_details = []

    # ChannelSync chunks
    if channelsync_skus:
        logging.info(f"Fetching {len(channelsync_skus)} SKU details via ChannelSync API...")
        chunk_size = 10
        for i in range(0, len(channelsync_skus), chunk_size):
            sku_chunk = channelsync_skus[i:i + chunk_size]
            logging.info(f"Processing ChannelSync chunk {i//chunk_size + 1}: {len(sku_chunk)} SKUs")
            chunk_response = fetch_channelsync_sku_details(sku_chunk)
            if chunk_response and chunk_response.get('data'):
                sku_details.extend(normalize_channelsync_response(chunk_response))
            else:
                logging.error("Failed to fetch details for ChannelSync SKU chunk")
                send_to_discord(
                    "Failed to fetch details for ChannelSync SKU chunk",
                    title="ChannelSync SKU Details Error",
                    color=0xFF0000,
                )

    # Eseller chunks
    if eseller_skus:
        logging.info(f"Fetching {len(eseller_skus)} SKU details via Eseller API...")
        chunk_size = 10
        for i in range(0, len(eseller_skus), chunk_size):
            sku_chunk = eseller_skus[i:i + chunk_size]
            logging.info(f"Processing Eseller SKU chunk {i//chunk_size + 1}: {len(sku_chunk)} SKUs")
            chunk_response = fetch_sku_details(sku_chunk)
            if chunk_response and chunk_response.get('status'):
                chunk_data = chunk_response.get('data', {})
                sku_list = []
                for sku, details in chunk_data.items():
                    details['sku'] = sku
                    sku_list.append(details)
                sku_details.extend(sku_list)
            else:
                logging.error("Failed to fetch details for Eseller SKU chunk")
                send_to_discord("Failed to fetch details for Eseller SKU chunk", title="SKU Details Error", color=0xFF0000)

    # Convert the response to a DataFrame if data was fetched
    sku_details_df = pd.DataFrame()
    if sku_details:
        try:
            sku_details_df = pd.DataFrame(sku_details)
            # Check if 'sku' column exists in the API response
            if 'sku' not in sku_details_df.columns:
                logging.error("API response does not contain 'sku' column")
                send_to_discord("API response does not contain 'sku' column", title="SKU Details Error", color=0xFF0000)
        except Exception as e:
            logging.error(f"Error processing API response: {e}")
            send_to_discord(f"Error processing API response: {e}", title="SKU Details Error", color=0xFF0000)
    else:
        logging.warning("No SKU details fetched from API.")
        send_to_discord("No SKU details fetched from API.", title="SKU Details Warning", color=0xFFFF00)

    # Merge SKU details with Label and Non-Label vendors orders
    if not sku_details_df.empty:
        logging.info("Merging SKU details with Label and Non-Label vendors orders...")
        try:
            # Merge Label orders
            if not label_vendors_orders.empty:
                label_vendors_orders = pd.merge(
                    label_vendors_orders,
                    sku_details_df,
                    on='sku',
                    how='left'
                )
            # Merge Non-Label orders
            if not non_label_vendors_orders.empty:
                non_label_vendors_orders = pd.merge(
                    non_label_vendors_orders,
                    sku_details_df,
                    on='sku',
                    how='left'
                )
            logging.info("SKU details merged successfully.")
        except Exception as e:
            logging.error(f"Error merging SKU details: {e}")
            send_to_discord(f"Error merging SKU details: {e}", title="SKU Details Error", color=0xFF0000)
    else:
        logging.warning("No SKU details available to merge.")

    # ===== PERFORM VALIDATION CHECKS =====
    logging.info("Performing validation checks for eBay flags...")
    
    # Combine all processed orders for validation (now with vendor_qty merged)
    all_orders_for_validation = pd.concat([label_vendors_orders, non_label_vendors_orders], ignore_index=True)
    
    if not all_orders_for_validation.empty:
        # Perform inventory validation (RED flags)
        logging.info("Performing eBay inventory validation...")
        red_flags = perform_inventory_validation(all_orders_for_validation)
        all_flags.extend(red_flags)
        logging.info(f"Found {len(red_flags)} RED flag orders (OOS)")
        
        # Perform address validation (RED & YELLOW flags)
        logging.info("Performing eBay address validation...")
        address_flags = perform_address_validation(all_orders_for_validation)
        all_flags.extend(address_flags)
        
        # Count address flags by type
        invalid_address_count = len([f for f in address_flags if f['flag_type'] == 'RED'])
        modified_address_count = len([f for f in address_flags if f['flag_type'] == 'YELLOW'])
        logging.info(f"Found {invalid_address_count} RED flag orders (Invalid Address)")
        logging.info(f"Found {modified_address_count} YELLOW flag orders (Modified Address)")
        
        # Perform multipack validation (YELLOW flags)
        logging.info("Performing eBay multipack validation...")
        multipack_flags = perform_multipack_validation(all_orders_for_validation)
        all_flags.extend(multipack_flags)
        logging.info(f"Found {len(multipack_flags)} YELLOW flag orders (Multipack)")
        
        # Perform shipping validation (YELLOW flags)
        logging.info("Performing eBay shipping validation...")
        shipping_flags = perform_shipping_validation(all_orders_for_validation)
        all_flags.extend(shipping_flags)
        logging.info(f"Found {len(shipping_flags)} YELLOW flag orders (High Shipping)")
        
        # Perform order status validation (RED & YELLOW flags)
        logging.info("Performing eBay order status validation...")
        order_status_flags = perform_order_status_validation(all_orders_for_validation)
        all_flags.extend(order_status_flags)
        logging.info(f"Found {len(order_status_flags)} order status flags")
        
        logging.info(f"Total validation flags identified: {len(all_flags)}")
    else:
        logging.warning("No eBay orders available for validation")
        all_flags = []
    
    # ===== ADDITIONAL FLAGS PROCESSING =====
    # Add YELLOW flags for New SKU orders (after all validations are complete)
    if not new_skus_orders.empty:
        logging.info("Adding YELLOW flags for eBay New SKU orders...")
        for _, row in new_skus_orders.iterrows():
            new_sku_flag = {
                'flag_type': 'YELLOW',
                'order_id': row['order-id'],
                'sku': row['sku'],
                'vendor_name': row.get('vendor_name', 'N/A'),
                'reason': 'New SKU',
                'details': 'New SKU requiring attention'
            }
            all_flags.append(new_sku_flag)
        logging.info(f"Added {len(new_skus_orders)} YELLOW flags for eBay New SKU orders")
    
    # Add YELLOW flags for BULKBUY orders (after all validations are complete)  
    has_actual_bulk_buy_orders = not bulk_buy_orders.empty and 'order-id' in bulk_buy_orders.columns
    if has_actual_bulk_buy_orders:
        logging.info("Adding YELLOW flags for eBay BULKBUY orders...")
        for _, row in bulk_buy_orders.iterrows():
            bulk_buy_flag = {
                'flag_type': 'YELLOW',
                'order_id': row['order-id'],
                'sku': row['sku'],
                'vendor_name': row.get('vendor_name', 'N/A'),
                'reason': 'Bulk Buy Item',
                'details': 'Bulk buy order requiring attention'
            }
            all_flags.append(bulk_buy_flag)
        logging.info(f"Added {len(bulk_buy_orders)} YELLOW flags for eBay BULKBUY orders")
    elif not bulk_buy_orders.empty:
        logging.warning("eBay BULKBUY orders found but missing 'order-id' column. Skipping YELLOW flag assignment.")
    else:
        logging.info("No eBay BULKBUY orders found. Skipping YELLOW flag assignment.")
    
    # Add YELLOW flags for RETURNS orders (after all validations are complete)
    has_actual_returns_orders = not returns_orders.empty and 'order-id' in returns_orders.columns
    actual_returns_orders = returns_orders if has_actual_returns_orders else None
    
    if has_actual_returns_orders:
        logging.info("Adding YELLOW flags for eBay RETURNS orders...")
        for _, row in actual_returns_orders.iterrows():
            returns_flag = {
                'flag_type': 'YELLOW',
                'order_id': row['order-id'],
                'sku': row['sku'],
                'vendor_name': row.get('vendor_name', 'N/A'),
                'reason': 'Returns Item',
                'details': 'Returns order requiring attention (New condition, not sold)'
            }
            all_flags.append(returns_flag)
        logging.info(f"Added {len(actual_returns_orders)} YELLOW flags for eBay RETURNS orders")
    else:
        logging.info("No eBay RETURNS orders found. Skipping YELLOW flag assignment.")
    
    # Create GREEN flags for orders that passed all validations
    flagged_order_ids = set([f['order_id'] for f in all_flags])
    label_non_label_order_ids = set()
    if not label_vendors_orders.empty:
        label_non_label_order_ids.update(label_vendors_orders['order-id'].tolist())
    if not non_label_vendors_orders.empty:
        label_non_label_order_ids.update(non_label_vendors_orders['order-id'].tolist())
    
    # GREEN orders are only Label and Non-Label orders that passed all validations
    # (excluding New SKU and BULKBUY orders which are always YELLOW)
    green_order_ids = label_non_label_order_ids - flagged_order_ids
    green_orders_count = len(green_order_ids)
    
    # Create GREEN flags for orders that passed all validations
    green_flags = []
    for order_id in green_order_ids:
        # Find the order details from label or non-label vendors
        order_row = None
        vendor_type = "Unknown"
        
        if not label_vendors_orders.empty:
            matching_rows = label_vendors_orders[label_vendors_orders['order-id'] == order_id]
            if not matching_rows.empty:
                order_row = matching_rows.iloc[0]
                vendor_type = "Label Vendor"
        
        if order_row is None and not non_label_vendors_orders.empty:
            matching_rows = non_label_vendors_orders[non_label_vendors_orders['order-id'] == order_id]
            if not matching_rows.empty:
                order_row = matching_rows.iloc[0]
                vendor_type = "Non-Label Vendor"
        
        if order_row is not None:
            green_flag = {
                'flag_type': 'GREEN',
                'order_id': order_id,
                'sku': order_row.get('sku', 'N/A'),
                'vendor_name': order_row.get('vendor_name', 'N/A'),
                'reason': 'No Issues Found',
                'details': f'{vendor_type} - Passed all validations'
            }
            green_flags.append(green_flag)
    
    # Add GREEN flags to all_flags for complete tracking
    all_flags.extend(green_flags)
    logging.info(f"Added {len(green_flags)} GREEN flags for eBay orders that passed all validations")

    # Create MASTER summary sheet
    logging.info("Creating eBay MASTER summary sheet...")
    master_summary_df, master_flags_df = create_master_summary(
        label_vendors_orders, non_label_vendors_orders, new_skus_orders, bulk_buy_orders, returns_orders, all_flags, has_actual_bulk_buy_orders, has_actual_returns_orders, actual_returns_orders
    )

    # Define columns to remove (keep Ship To address fields for output)
    columns_to_remove = [
    'Sales Record Number',
    'Buyer Username',
    'Buyer Name',
    'Buyer Email',
    'Buyer Address 1',
    'Buyer Address 2',
    'Buyer City',
    'Buyer State',
    'Buyer Zip',
    'Buyer Country',
    'Buyer Tax Identifier Name',
    'Buyer Tax Identifier Value',
    'Sold Via Promoted Listings',
    'Shipping And Handling',
    'Item Location',
    'Item Zip Code',
    'Item Country',
    'eBay Collect And Remit Tax Rate',
    'eBay Collect And Remit Tax Type',
    'eBay Reference Name',
    'eBay Reference Value',
    'Tax Status',
    'Seller Collected Tax',
    'eBay Collected Tax',
    'Electronic Waste Recycling Fee',
    'Mattress Recycling Fee',
    'Battery Recycling Fee',
    'White Goods Disposal Tax',
    'Tire Recycling Fee',
    'Additional Fee',
    'Lumber Fee',
    'Prepaid Wireless Fee',
    'Road Improvement And Food Delivery Fee',
    'eBay Collected Charges',
    'Total Price',
    'eBay Collected Tax and Fees Included in Total',
    'Payment Method',
    'Sale Date',
    'Minimum Estimated Delivery Date',
    'Shipped On Date',
    'Feedback Left',
    'Feedback Received',
    'My Item Note',
    'PayPal Transaction ID',
    'Shipping Service',
    'Tracking Number',
    'Transaction ID',
    'Variation Details',
    'Global Shipping Program',
    'Global Shipping Reference ID',
    'Click And Collect',
    'Click And Collect Reference Number',
    'eBay Plus',
    'Authenticity Verification Program',
    'Authenticity Verification Status',
    'Authenticity Verification Outcome Reason',
    'PSA Vault Program',
    'Vault Fulfillment Type',
    'eBay Fulfillment Program',
    'Tax City',
    'Tax State',
    'Tax Zip',
    'Tax Country',
    'eBay International Shipping'
    ]

    # Drop unnecessary columns from Label and Non-Label Vendors' reports
    if not label_vendors_orders.empty:
        label_vendors_orders = label_vendors_orders.drop(columns=columns_to_remove, errors='ignore')
    if not non_label_vendors_orders.empty:
        non_label_vendors_orders = non_label_vendors_orders.drop(columns=columns_to_remove, errors='ignore')

    # Prepare order counts data
    counts_data = {
        'Order Type': ['Label Vendors Orders', 'Non-Label Vendors Orders', 'Total Orders'],
        'Order Count': [label_vendors_count, non_label_vendors_count, total_order_count]
    }
    counts_df = pd.DataFrame(counts_data)

    if not new_skus_orders.empty and not sku_details_df.empty:
        # Merge only needed columns from sku_details_df
        if 'sku' in sku_details_df.columns and 'our_cost_price' in sku_details_df.columns:
            new_skus_orders = pd.merge(
                new_skus_orders,
                sku_details_df[['sku', 'our_cost_price']],
                on='sku',
                how='left'
            )
        else:
            logging.warning("SKU details missing 'our_cost_price' column")

    if not new_skus_orders.empty:
        store_new_skus_in_db(new_skus_orders, 'eBay')
    # Calculate address validation statistics
    valid_addresses = 0
    modified_addresses = 0
    invalid_addresses = 0

    if not all_processed_orders.empty and 'address_validity' in all_processed_orders.columns:
        valid_addresses = len(all_processed_orders[all_processed_orders['address_validity'] == 'VALID'])
        modified_addresses = len(all_processed_orders[all_processed_orders['address_validity'] == 'MODIFIED'])
        invalid_addresses = len(all_processed_orders[all_processed_orders['address_validity'] == 'INVALID'])

    # Count flags by type for reporting
    red_flag_count = len([f for f in all_flags if f['flag_type'] == 'RED'])
    yellow_flag_count = len([f for f in all_flags if f['flag_type'] == 'YELLOW'])
    
    # Count specific RED flag reasons
    low_qty_count = len([f for f in all_flags if f['flag_type'] == 'RED' and f['reason'] == 'OOS'])
    invalid_address_count = len([f for f in all_flags if f['flag_type'] == 'RED' and f['reason'] == 'Invalid Address'])
    critical_address_count = len([f for f in all_flags if f['flag_type'] == 'RED' and f['reason'] == 'Critical Address Issue'])
    
    # Count specific YELLOW flag reasons
    multipack_count = len([f for f in all_flags if f['flag_type'] == 'YELLOW' and f['reason'] == 'Multipack Item'])
    high_shipping_count = len([f for f in all_flags if f['flag_type'] == 'YELLOW' and f['reason'] == 'High Shipping Cost'])
    special_shipping_count = len([f for f in all_flags if f['flag_type'] == 'YELLOW' and f['reason'] == 'Special Shipping Type'])
    modified_address_count = len([f for f in all_flags if f['flag_type'] == 'YELLOW' and f['reason'] == 'Modified Address'])
    new_sku_count = len([f for f in all_flags if f['flag_type'] == 'YELLOW' and f['reason'] == 'New SKU'])
    bulk_buy_count = len([f for f in all_flags if f['flag_type'] == 'YELLOW' and f['reason'] == 'Bulk Buy Item'])
    returns_count = len([f for f in all_flags if f['flag_type'] == 'YELLOW' and f['reason'] == 'Returns Item'])

    # Prepare the final log message with validation results
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    log_message = (
        f"**Timestamp:** {timestamp}\n"
        f"**Total Label Vendors Orders:** {label_vendors_count}\n"
        f"**Total Non-Label Vendors Orders:** {non_label_vendors_count}\n"
        f"**Total Orders:** {total_order_count}\n"
        f"**New SKUs Found:** {len(new_skus_orders)}\n"
        f"**BulkBuy Orders:** {len(bulk_buy_orders) if has_actual_bulk_buy_orders and 'order-id' in bulk_buy_orders.columns else 0}\n"
        f"**Returns Orders:** {len(actual_returns_orders) if has_actual_returns_orders else 0}\n"
        f"**Removed Orders (RET/INV):** {len(removed_orders)}\n\n"
        f"**VALIDATION RESULTS:**\n"
        f"🔴 **RED Flags (Total):** {red_flag_count}\n"
        f"   - OOS: {low_qty_count}\n"
        f"   - Invalid Address: {invalid_address_count}\n"
        f"   - Critical Address Issue: {critical_address_count}\n"
        f"🟡 **YELLOW Flags (Total):** {yellow_flag_count}\n"
        f"   - Multipack Items: {multipack_count}\n"
        f"   - High Shipping Cost: {high_shipping_count}\n"
        f"   - Special Shipping Type (LTL/BOL): {special_shipping_count}\n"
        f"   - Modified Address: {modified_address_count}\n"
        f"   - New SKU Orders: {new_sku_count}\n"
        f"   - Bulk Buy Orders: {bulk_buy_count}\n"
        f"   - Returns Orders: {returns_count}\n"
        f"🟢 **GREEN Orders (No Issues):** {green_orders_count}\n"
        f"   - Label/Non-Label orders that passed all validations"
    )

    # Send the final log to Discord
    send_to_discord(log_message, title="eBay Unshipped Orders Summary with Validations", color=0x00FF00)

    # Define custom column order for eBay Label and Non-Label Vendors
    ebay_custom_column_order = [
        'vendor_name', 'order-id', 'Paid On Date', 'Ship By Date', 'Ship To Phone', 'sku', 'keyfield',
        'Quantity', 'our_cost_price', 'upc', 'multipack_qty', 'shipping_type', 'Item Title',
        'Ship To Name', 'Ship To Address 1', 'Ship To Address 2', 'Ship To City', 'Ship To State',
        'Ship To Zip', 'Ship To Country', 'address_validity', 'corrected_address', 'Maximum Estimated Delivery Date', 'Item Number', 'Sold For',
        'Buyer Note', 'new_sku', 'prefix', 'cost_price', 'discount', 'handling_charge',
        'credit_card_charge', 'other_charge', 'floor_percentage', 'ceiling_percentage', 'map_price',
        'brand_map_price', 'promotion_price', 'promotion_start', 'promotion_end', 'is_map', 'brand',
        'price_recal', 'asin', 'sku_status', 'red_alert', 'shipping_price', 'commission', 'profit',
        'address', 'city', 'state', 'pincode', 'country', 'vendor_qty', 'item_weight',
        'item_weight_unit', 'item_length', 'item_length_unit', 'item_height', 'item_height_unit',
        'item_width', 'item_width_unit', 'shipping_weight', 'shipping_weight_unit', 'shipping_width',
        'shipping_width_unit', 'shipping_height', 'shipping_height_unit', 'shipping_length',
        'shipping_length_unit', 'pkg_dimension', 'handling', 'actual_cost_price', 'promotion_startdate',
        'promotion_enddate', 'discountPrice', 'total_charge', 'be_price', 'floor_price', 'ceiling_price', 'map'
    ]

    # Function to reorder columns for eBay
    def reorder_ebay_columns(df, column_order):
        if df.empty:
            return df
        existing_columns = df.columns.tolist()
        ordered_columns = [col for col in column_order if col in existing_columns]
        remaining_columns = [col for col in existing_columns if col not in ordered_columns]
        final_order = ordered_columns + remaining_columns
        return df[final_order]

    # Reorder columns for eBay Label and Non-Label Vendors
    if not label_vendors_orders.empty:
        label_vendors_orders = reorder_ebay_columns(label_vendors_orders, ebay_custom_column_order)
        logging.info("Reordered columns for eBay Label Vendors")

    if not non_label_vendors_orders.empty:
        non_label_vendors_orders = reorder_ebay_columns(non_label_vendors_orders, ebay_custom_column_order)
        logging.info("Reordered columns for eBay Non-Label Vendors")

    # Save output reports with color formatting
    output_file_path = os.path.join(output_path, 'eBay_Unshipped_Report.xlsx')
    logging.info(f"Saving all eBay reports with flags formatting to {output_file_path}...")

    with pd.ExcelWriter(output_file_path, engine='xlsxwriter') as writer:
        # Save MASTER sheet first with flags formatting
        workbook = writer.book
        
        # MASTER sheet with special formatting
        master_summary_df.to_excel(writer, sheet_name='MASTER', index=False, startrow=0)
        worksheet = writer.sheets['MASTER']
        
        # Create formats for MASTER sheet
        header_format = workbook.add_format({
            'bold': True,
            'bg_color': '#D7E4BC',
            'border': 1
        })
        
        red_format = workbook.add_format({
            'bg_color': '#FFCDD2',
            'border': 1
        })
        
        yellow_format = workbook.add_format({
            'bg_color': '#FFF9C4',
            'border': 1
        })
        
        green_format = workbook.add_format({
            'bg_color': '#C8E6C9',
            'border': 1
        })
        
        # Add a header for the flags section
        flags_start_row = len(master_summary_df) + 2
        worksheet.write(flags_start_row, 0, 'VALIDATION FLAGS DETAILS', header_format)
        
        # Apply conditional formatting to flags based on flag type
        flags_data_start = flags_start_row + 2
        if not master_flags_df.empty:
            for idx, row in master_flags_df.iterrows():
                row_num = flags_data_start + idx
                if row['Flag_Type'] == 'RED':
                    for col in range(len(master_flags_df.columns)):
                        worksheet.write(row_num, col, row.iloc[col], red_format)
                elif row['Flag_Type'] == 'YELLOW':
                    for col in range(len(master_flags_df.columns)):
                        worksheet.write(row_num, col, row.iloc[col], yellow_format)
                elif row['Flag_Type'] == 'GREEN':
                    for col in range(len(master_flags_df.columns)):
                        worksheet.write(row_num, col, row.iloc[col], green_format)
        
        # Auto-adjust column widths
        worksheet.set_column('A:F', 15)
        
        # Other sheets with color formatting
        label_vendors_orders.to_excel(writer, sheet_name='Label_Vendors', index=False)
        if not label_vendors_orders.empty:
            apply_color_formatting_to_sheet(writer, 'Label_Vendors', label_vendors_orders, all_flags)
        
        non_label_vendors_orders.to_excel(writer, sheet_name='Non_Label_Vendors', index=False)
        if not non_label_vendors_orders.empty:
            apply_color_formatting_to_sheet(writer, 'Non_Label_Vendors', non_label_vendors_orders, all_flags)
        
        # Other sheets without special formatting
        unknown_vendors_orders.to_excel(writer, sheet_name='Unknown_Vendors', index=False)
        sku_counts_df.to_excel(writer, sheet_name='SKU_Counts_Report', index=False)
        counts_df.to_excel(writer, sheet_name='Order_Counts', index=False)
        vendor_order_counts.to_excel(writer, sheet_name='Vendor_Order_Counts', index=False)
        new_skus_orders.to_excel(writer, sheet_name='New_SKU_Report', index=False)
        removed_orders.to_excel(writer, sheet_name='Removed_Orders', index=False)
        bulk_buy_orders.to_excel(writer, sheet_name='Bulk_Buy_Orders', index=False)
        returns_orders.to_excel(writer, sheet_name='Returns_Orders', index=False)

    logging.info("Processing complete. All reports have been saved.")
    logging.info("eBay Unshipped Orders Processing finished successfully!")
    time.sleep(360000)