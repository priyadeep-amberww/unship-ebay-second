"""
FedEx Address Validation API Module

This module provides clean, simple functions to validate addresses using the FedEx API.
It includes authentication, address validation, and result processing capabilities.
"""

import requests
import logging
import re

# =============================================================================
# FedEx API Configuration
# =============================================================================

# Production FedEx API Credentials
FEDEX_CLIENT_ID = 'l7ae14c20504e841929541dc15afe1153f'
FEDEX_CLIENT_SECRET = '0fc7558d-eb50-4315-b64f-a0d9359493e9'
FEDEX_TOKEN_URL = 'https://apis.fedex.com/oauth/token'
FEDEX_API_URL = 'https://apis.fedex.com/address/v1/addresses/resolve'

def get_fedex_credentials():
    """
    Get FedEx API credentials configuration.
    
    Returns:
        dict: Configuration dictionary with API credentials and URLs
    """
    return {
        'client_id': FEDEX_CLIENT_ID,
        'client_secret': FEDEX_CLIENT_SECRET,
        'token_url': FEDEX_TOKEN_URL,
        'api_url': FEDEX_API_URL,
        'environment': 'Production'
    }

# =============================================================================
# Authentication Functions
# =============================================================================

def get_fedex_access_token():
    """
    Get access token from FedEx API for authentication.
    
    Returns:
        str: Access token if successful, None if failed
    """
    try:
        credentials = get_fedex_credentials()
        
        headers = {
            'Content-Type': 'application/x-www-form-urlencoded'
        }
        
        data = {
            'grant_type': 'client_credentials',
            'client_id': credentials['client_id'],
            'client_secret': credentials['client_secret']
        }
        
        logging.info("Requesting FedEx access token...")
        response = requests.post(credentials['token_url'], headers=headers, data=data)
        
        if response.status_code != 200:
            logging.error(f"FedEx token error: Status {response.status_code}")
            return None
            
        response.raise_for_status()
        token_data = response.json()
        
        if 'access_token' not in token_data:
            logging.error(f"No access token in response: {token_data}")
            return None
            
        return token_data.get('access_token')
        
    except requests.exceptions.RequestException as e:
        logging.error(f"Failed to get FedEx access token: {e}")
        if hasattr(e, 'response') and e.response:
            logging.error(f"Response content: {e.response.text}")
        return None

# =============================================================================
# Address Validation Functions
# =============================================================================

def validate_address(access_token, address_data):
    """
    Validate an address using the FedEx API.
    
    Args:
        access_token (str): FedEx API access token
        address_data (dict): Address data containing ship-address-1, ship-city, etc.
    
    Returns:
        dict: FedEx API response containing validation results
    """
    try:
        headers = {
            'Authorization': f'Bearer {access_token}',
            'Content-Type': 'application/json'
        }
        
        # Clean and prepare address data
        street_line_1 = str(address_data.get('ship-address-1', '')).strip()
        street_line_2 = str(address_data.get('ship-address-2', '')).strip()
        city = str(address_data.get('ship-city', '')).strip()
        
        # Normalize state and postal code
        raw_state = str(address_data.get('ship-state', '')).strip()
        state = normalize_state_code(raw_state)
        
        raw_postal = str(address_data.get('ship-postal-code', '')).strip()
        postal_code = normalize_postal_code(raw_postal)
        
        # Prepare street lines (remove empty ones)
        street_lines = [line for line in [street_line_1, street_line_2] if line]
        if not street_lines:
            street_lines = ['']  # At least one empty string if both are empty
            
        # Prepare API payload with strict validation settings
        payload = {
            'addressesToValidate': [
                {
                    'address': {
                        'streetLines': street_lines,
                        'city': city,
                        'stateOrProvinceCode': state,
                        'postalCode': postal_code,
                        'countryCode': 'US'
                    }
                }
            ],
            'options': {
                'matchMode': 'EXACT',  # Use exact matching
                'maximumNumberOfSuggestions': 5,
                'includeRelatedAddresses': True,
                'validateAddressAccuracy': True,
                'checkResidentialStatus': True,
                'requireDpvConfirmation': True,
                'requireDpvMatchCode': True,
                'returnParsedElements': True,
                'returnDpvAttributes': True
            }
        }
        
        # Make API request
        response = requests.post(FEDEX_API_URL, headers=headers, json=payload)
        
        if response.status_code != 200:
            logging.error(f"FedEx API error: Status {response.status_code}")
            return {
                'customValidationStatus': 'INVALID', 
                'invalidReason': f'API Error: Status {response.status_code}'
            }
            
        response.raise_for_status()
        response_json = response.json()
        
        return response_json
        
    except requests.exceptions.RequestException as e:
        logging.error(f"Address validation failed: {e}")
        if hasattr(e, 'response') and e.response:
            logging.error(f"Response content: {e.response.text}")
        return {
            'customValidationStatus': 'INVALID', 
            'invalidReason': f'Request Error: {str(e)}'
        }

def enhance_validation(fedex_response, original_address_data=None):
    """
    Process and enhance FedEx validation results with basic, practical validation.
    Only flags addresses that have real delivery issues or significant corrections needed.
    
    Args:
        fedex_response (dict): Raw FedEx API response
        original_address_data (dict): Original address data for comparison
    
    Returns:
        dict: Enhanced validation result with customValidationStatus and additional data
    """
    try:
        if 'output' not in fedex_response:
            return {
                'customValidationStatus': 'INVALID', 
                'invalidReason': 'No output in FedEx response'
            }
        
        # Check for API-level errors
        if 'errors' in fedex_response:
            error_messages = []
            for error in fedex_response.get('errors', []):
                code = error.get('code', '')
                message = error.get('message', '')
                error_messages.append(f"{code}: {message}")
            
            if error_messages:
                error_str = "; ".join(error_messages)
                return {
                    'customValidationStatus': 'INVALID', 
                    'invalidReason': f'API Errors: {error_str}'
                }
        
        # Get resolved and suggested addresses from response
        resolved_addresses = fedex_response['output'].get('resolvedAddresses', [])
        suggested_addresses = fedex_response['output'].get('suggestedAddresses', [])
        
        # Check for critical output-level messages
        output_messages = fedex_response['output'].get('customerMessages', [])
        for message in output_messages:
            code = message.get('code', '')
            msg_text = message.get('message', '')
            if any(error_term in code.upper() for error_term in ['ERROR', 'INVALID', 'NOTFOUND']):
                return {
                    'customValidationStatus': 'INVALID', 
                    'invalidReason': f'API Message: {code} - {msg_text}'
                }
        
        # Process resolved addresses (primary validation result)
        if resolved_addresses:
            resolved = resolved_addresses[0]
            
            # Check for critical errors in resolved address
            customer_messages = resolved.get('customerMessages', [])
            critical_errors = []
            
            for message in customer_messages:
                code = message.get('code', '')
                msg_text = message.get('message', '')
                
                # Only flag truly critical errors that affect delivery
                if any(critical_term in code.upper() for critical_term in ['NOTFOUND', 'UNDELIVERABLE', 'INVALID']):
                    critical_errors.append(f"{code}: {msg_text}")
            
            # Mark as invalid if critical errors exist
            if critical_errors:
                # Parse error messages for more specific feedback
                error_details = []
                for error in critical_errors:
                    if 'NOTFOUND' in error.upper():
                        error_details.append("Address not found in postal database")
                    elif 'UNDELIVERABLE' in error.upper():
                        error_details.append("Address cannot receive mail delivery")
                    elif 'INVALID' in error.upper():
                        error_details.append("Address format is invalid")
                    else:
                        error_details.append(error)
                
                detailed_reason = "; ".join(error_details) if error_details else "; ".join(critical_errors)
                return {
                    'customValidationStatus': 'INVALID',
                    'resolvedAddress': resolved,
                    'invalidReason': detailed_reason
                }
            
            # Check DPV (Delivery Point Validation) status
            attributes = resolved.get('attributes', {})
            dpv_confirmation = attributes.get('dpvConfirmation', '')
            
            # DPV confirmation 'N' means address not found in USPS database - this is critical
            if dpv_confirmation == 'N':
                return {
                    'customValidationStatus': 'INVALID',
                    'resolvedAddress': resolved,
                    'invalidReason': 'Address not confirmed by USPS - delivery may fail'
                }
            
            # Basic validation: Check for significant corrections only
            if original_address_data:
                critical_changes = has_critical_address_changes(original_address_data, resolved)
                if critical_changes:  # Now returns list of changes
                    change_summary = ", ".join(critical_changes)
                    return {
                        'customValidationStatus': 'MODIFIED',
                        'resolvedAddress': resolved,
                        'effectiveAddress': resolved.get('effectiveAddress', {}),
                        'modificationReason': f'MODIFIED - {change_summary}'
                    }
                
            # Address is valid and acceptable - return resolved address data
            parsed_address = resolved.get('effectiveAddress', {})
            return {
                'customValidationStatus': 'VALID',
                'resolvedAddress': resolved,
                'effectiveAddress': parsed_address
            }
            
        # Process suggested addresses (fallback when no resolved address)
        elif suggested_addresses:
            suggested = suggested_addresses[0]
            
            # Suggested addresses usually mean the original had issues
            return {
                'customValidationStatus': 'MODIFIED',
                'suggestedAddress': suggested,
                'modificationReason': 'Address suggestion provided by FedEx'
            }
            
        # No addresses found - this is definitely invalid
        else:
            return {
                'customValidationStatus': 'INVALID',
                'invalidReason': 'No resolved or suggested addresses found'
            }
            
    except Exception as e:
        logging.error(f"Error enhancing validation: {e}")
        return {
            'customValidationStatus': 'INVALID', 
            'invalidReason': f'Processing Error: {str(e)}'
        }

def has_critical_address_changes(original_address, resolved_address):
    """
    Check for critical address changes that require attention.
    Only flags significant changes like wrong house numbers, street names, 
    city corrections, or 4-digit vs 5-digit ZIP codes.
    
    Args:
        original_address (dict): Original input address data
        resolved_address (dict): FedEx resolved address data
    
    Returns:
        bool: True if critical changes detected, False if acceptable
    """
    try:
        # Get original address components
        orig_street1 = str(original_address.get('ship-address-1', '')).strip()
        orig_city = str(original_address.get('ship-city', '')).strip()
        orig_state = str(original_address.get('ship-state', '')).strip().upper()
        orig_postal = str(original_address.get('ship-postal-code', '')).strip()
        
        # Get FedEx resolved address components
        effective_address = resolved_address.get('effectiveAddress', {})
        parsed_address = resolved_address.get('parsedAddress', {})
        
        # Get FedEx street lines
        fedex_street_lines = []
        if 'streetLines' in effective_address:
            fedex_street_lines = effective_address['streetLines']
        elif 'streetLines' in parsed_address:
            fedex_street_lines = parsed_address['streetLines']
        elif 'address' in resolved_address and 'streetLines' in resolved_address['address']:
            fedex_street_lines = resolved_address['address']['streetLines']
        elif 'streetLinesToken' in resolved_address:
            fedex_street_lines = resolved_address['streetLinesToken']
        
        fedex_street1 = fedex_street_lines[0] if len(fedex_street_lines) > 0 else ''
        
        # Get other FedEx components - check multiple possible locations
        fedex_city = (
            effective_address.get('city', '') or 
            parsed_address.get('city', '') or 
            resolved_address.get('city', '') or
            (resolved_address.get('address', {}).get('city', ''))
        ).strip()
        
        fedex_state = str(
            effective_address.get('stateOrProvinceCode', '') or 
            parsed_address.get('stateOrProvinceCode', '') or 
            resolved_address.get('stateOrProvinceCode', '') or
            (resolved_address.get('address', {}).get('stateOrProvinceCode', ''))
        ).strip().upper()
        
        fedex_postal = str(
            effective_address.get('postalCode', '') or 
            parsed_address.get('postalCode', '') or 
            resolved_address.get('postalCode', '') or
            (resolved_address.get('address', {}).get('postalCode', ''))
        ).strip()
        
        critical_changes = []
        
        # 1. Check for house number changes (critical)
        orig_house_num = extract_house_number(orig_street1)
        fedex_house_num = extract_house_number(fedex_street1)
        if orig_house_num and fedex_house_num and orig_house_num != fedex_house_num:
            critical_changes.append("HOUSE_NUMBER")
        
        # 2. Check for street name changes (critical) - but handle multi-line addresses
        if has_street_name_change_multiline(orig_street1, fedex_street_lines):
            critical_changes.append("STREET_NAME")
        
        # 3. Check for city changes (critical, except known variations)
        if has_significant_city_change(orig_city, fedex_city):
            critical_changes.append("CITY")
        
        # 4. Check for state changes (critical)
        if orig_state and fedex_state and normalize_state_code(orig_state) != normalize_state_code(fedex_state):
            critical_changes.append("STATE")
        
        # 5. Check for ZIP code issues (only flag if original is too short or completely different)
        if has_critical_zip_change(orig_postal, fedex_postal):
            critical_changes.append("ZIP")
        
        # Log critical changes if any found
        if critical_changes:
            logging.info(f"Critical address changes detected: {', '.join(critical_changes)}")
            return critical_changes  # Return list of changes instead of True/False
        
        return []  # Return empty list instead of False
        
    except Exception as e:
        logging.error(f"Error checking critical address changes: {e}")
        # If we can't check, assume it's OK to avoid false positives
        return []

def extract_house_number(street_address):
    """
    Extract house number from street address.
    
    Args:
        street_address (str): Street address
    
    Returns:
        str: House number or empty string if not found
    """
    if not street_address:
        return ''
    
    # Look for number at the beginning of the address
    match = re.match(r'^(\d+)', street_address.strip())
    return match.group(1) if match else ''

def has_street_name_change_multiline(original, fedex_street_lines):
    """
    Check if there's a significant street name change, handling multi-line FedEx responses.
    
    Args:
        original (str): Original street address (single line)
        fedex_street_lines (list): FedEx corrected street lines (potentially multiple lines)
    
    Returns:
        bool: True if street name actually changed
    """
    if not original or not fedex_street_lines:
        return False
    
    # Combine FedEx street lines into single string for comparison
    fedex_combined = ' '.join(fedex_street_lines).strip()
    
    # Use existing comparison logic
    return has_street_name_change(original, fedex_combined)

def has_street_name_change(original, fedex_corrected):
    """
    Check if there's a significant street name change (not just formatting).
    
    Args:
        original (str): Original street address
        fedex_corrected (str): FedEx corrected street address
    
    Returns:
        bool: True if street name actually changed
    """
    if not original or not fedex_corrected:
        return False
    
    # Normalize both addresses for comparison
    orig_words = normalize_street_for_comparison(original).split()
    fedex_words = normalize_street_for_comparison(fedex_corrected).split()
    
    # Remove house numbers and directionals for comparison
    orig_core = [w for w in orig_words if not w.isdigit() and w not in ['N', 'S', 'E', 'W', 'NE', 'NW', 'SE', 'SW']]
    fedex_core = [w for w in fedex_words if not w.isdigit() and w not in ['N', 'S', 'E', 'W', 'NE', 'NW', 'SE', 'SW']]
    
    # Remove common suffixes for core name comparison
    suffixes = ['ST', 'STREET', 'AVE', 'AVENUE', 'BLVD', 'BOULEVARD', 'DR', 'DRIVE', 'RD', 'ROAD', 'LN', 'LANE', 'CT', 'COURT', 'PL', 'PLACE', 'WAY', 'CIR', 'CIRCLE']
    orig_core = [w for w in orig_core if w not in suffixes]
    fedex_core = [w for w in fedex_core if w not in suffixes]
    
    # If core street names don't match, it's a significant change
    return orig_core != fedex_core

def has_significant_city_change(original, fedex_corrected):
    """
    Check if city change is significant (not just formatting or abbreviations).
    
    Args:
        original (str): Original city name
        fedex_corrected (str): FedEx corrected city name
    
    Returns:
        bool: True if significant city change
    """
    if not original or not fedex_corrected:
        return False
    
    # Normalize both - remove punctuation and normalize spaces
    import re
    orig_norm = re.sub(r'[^\w\s]', '', str(original).strip().upper())
    orig_norm = ' '.join(orig_norm.split())
    
    fedex_norm = re.sub(r'[^\w\s]', '', str(fedex_corrected).strip().upper())
    fedex_norm = ' '.join(fedex_norm.split())
    
    if orig_norm == fedex_norm:
        return False
    
    # Handle known acceptable variations
    acceptable_variations = [
        ('ST LOUIS PARK', 'SAINT LOUIS PARK'),
        ('ST PAUL', 'SAINT PAUL'),
        ('ST PETERSBURG', 'SAINT PETERSBURG'),
        ('ST LOUIS', 'SAINT LOUIS'),
        ('FT WORTH', 'FORT WORTH'),
        ('FT LAUDERDALE', 'FORT LAUDERDALE'),
        ('MT VERNON', 'MOUNT VERNON'),
        ('LAS VEGAS', 'LV'),
        ('NEW YORK', 'NY'),
        ('LOS ANGELES', 'LA'),
    ]
    
    for var1, var2 in acceptable_variations:
        if (orig_norm == var1 and fedex_norm == var2) or (orig_norm == var2 and fedex_norm == var1):
            return False
    
    # If cities are completely different, it's significant
    return True

def has_critical_zip_change(original, fedex_corrected):
    """
    Check if ZIP code change is critical.
    Only flag if original ZIP is too short (less than 5 digits) or completely different base ZIP.
    
    Args:
        original (str): Original ZIP code
        fedex_corrected (str): FedEx corrected ZIP code
    
    Returns:
        bool: True if critical ZIP change
    """
    if not original or not fedex_corrected:
        return False
    
    # Clean both ZIP codes
    orig_clean = ''.join(c for c in str(original) if c.isdigit())
    fedex_clean = ''.join(c for c in str(fedex_corrected) if c.isdigit())
    
    # If original ZIP is less than 5 digits, it's problematic
    if len(orig_clean) < 5:
        return True
    
    # If original ZIP is exactly 4 digits, it's definitely problematic
    if len(orig_clean) == 4:
        return True
    
    # Extract base ZIP (first 5 digits) from both
    orig_base = orig_clean[:5] if len(orig_clean) >= 5 else orig_clean
    fedex_base = fedex_clean[:5] if len(fedex_clean) >= 5 else fedex_clean
    
    # If base ZIP codes are different, it's critical
    if orig_base != fedex_base:
        return True
    
    # Adding ZIP+4 extension is acceptable, not critical
    return False

def normalize_street_for_comparison(street):
    """
    Simple street normalization for comparison.
    
    Args:
        street (str): Street address to normalize
    
    Returns:
        str: Normalized street address
    """
    if not street:
        return ''
    
    # Convert to uppercase and normalize whitespace
    normalized = ' '.join(str(street).strip().upper().split())
    
    # Remove periods from ordinal numbers and abbreviations
    normalized = re.sub(r'(\d+)(ST|ND|RD|TH)\.', r'\1\2', normalized)
    normalized = re.sub(r'\b(ST|AVE|BLVD|DR|RD|LN|CT|PL)\.', r'\1', normalized)
    
    return normalized

def normalize_postal_for_comparison(postal):
    """
    Normalize postal code for comparison.
    
    Args:
        postal (str): Postal code to normalize
    
    Returns:
        str: Normalized postal code
    """
    if not postal:
        return ''
    
    # Remove all non-alphanumeric characters
    cleaned = ''.join(c for c in str(postal) if c.isalnum())
    
    # For US ZIP codes, standardize format
    if len(cleaned) >= 5 and cleaned[:5].isdigit():
        base_zip = cleaned[:5]
        if len(cleaned) > 5:
            plus4 = cleaned[5:9] if len(cleaned) >= 9 else cleaned[5:]
            return f"{base_zip}-{plus4}"
        return base_zip
    
    return cleaned

def normalize_postal_component(postal):
    """
    Legacy function for backward compatibility.
    """
    return normalize_postal_for_comparison(postal)

# US State name to code mapping for normalization
US_STATE_MAPPING = {
    # Full state names
    'alabama': 'AL', 'alaska': 'AK', 'arizona': 'AZ', 'arkansas': 'AR', 'california': 'CA',
    'colorado': 'CO', 'connecticut': 'CT', 'delaware': 'DE', 'florida': 'FL', 'georgia': 'GA',
    'hawaii': 'HI', 'idaho': 'ID', 'illinois': 'IL', 'indiana': 'IN', 'iowa': 'IA',
    'kansas': 'KS', 'kentucky': 'KY', 'louisiana': 'LA', 'maine': 'ME', 'maryland': 'MD',
    'massachusetts': 'MA', 'michigan': 'MI', 'minnesota': 'MN', 'mississippi': 'MS', 'missouri': 'MO',
    'montana': 'MT', 'nebraska': 'NE', 'nevada': 'NV', 'new hampshire': 'NH', 'new jersey': 'NJ',
    'new mexico': 'NM', 'new york': 'NY', 'north carolina': 'NC', 'north dakota': 'ND', 'ohio': 'OH',
    'oklahoma': 'OK', 'oregon': 'OR', 'pennsylvania': 'PA', 'rhode island': 'RI', 'south carolina': 'SC',
    'south dakota': 'SD', 'tennessee': 'TN', 'texas': 'TX', 'utah': 'UT', 'vermont': 'VT',
    'virginia': 'VA', 'washington': 'WA', 'west virginia': 'WV', 'wisconsin': 'WI', 'wyoming': 'WY',
    
    # Territories and DC
    'district of columbia': 'DC', 'american samoa': 'AS', 'guam': 'GU', 
    'northern mariana islands': 'MP', 'puerto rico': 'PR', 'u.s. virgin islands': 'VI',
    
    # Territory cities (these should be flagged as errors)
    'pago pago': 'AS', 'pagopago': 'AS', 'hagatna': 'GU', 'agana': 'GU', 'saipan': 'MP',
    'san juan': 'PR', 'charlotte amalie': 'VI', 'st. thomas': 'VI', 'st thomas': 'VI',
    
    # Common abbreviations
    'wash': 'WA', 'penn': 'PA', 'mass': 'MA', 'mich': 'MI', 'tenn': 'TN', 'virg': 'VA',
    'n.c.': 'NC', 's.c.': 'SC', 'n.d.': 'ND', 's.d.': 'SD', 'w.v.': 'WV',
    'n. carolina': 'NC', 's. carolina': 'SC', 'n. dakota': 'ND', 's. dakota': 'SD', 'w. virginia': 'WV',
    'n carolina': 'NC', 's carolina': 'SC', 'n dakota': 'ND', 's dakota': 'SD', 'w virginia': 'WV'
}

def normalize_state_code(state_code):
    """
    Normalize state name or code to standard 2-letter code for FedEx API.
    
    Args:
        state_code (str): State name or code to normalize
    
    Returns:
        str: Standard 2-letter state code or "XX" if invalid
    """
    if not state_code:
        return ''
    
    # Get set of valid state codes
    valid_state_codes = {'AL', 'AK', 'AZ', 'AR', 'CA', 'CO', 'CT', 'DE', 'FL', 'GA', 'HI', 'ID', 'IL', 'IN', 'IA', 'KS', 'KY', 'LA', 'ME', 'MD', 'MA', 'MI', 'MN', 'MS', 'MO', 'MT', 'NE', 'NV', 'NH', 'NJ', 'NM', 'NY', 'NC', 'ND', 'OH', 'OK', 'OR', 'PA', 'RI', 'SC', 'SD', 'TN', 'TX', 'UT', 'VT', 'VA', 'WA', 'WV', 'WI', 'WY', 'DC', 'AS', 'GU', 'MP', 'PR', 'VI'}
    territory_codes = {'AS', 'GU', 'MP', 'PR', 'VI'}
    
    # Clean input
    state_code_upper = state_code.strip().upper()
    state_name_lower = state_code.strip().lower()
    
    # Check if already a valid 2-letter code
    if len(state_code_upper) == 2 and state_code_upper in valid_state_codes:
        return state_code_upper
    
    # Check mapping for state names and abbreviations
    if state_name_lower in US_STATE_MAPPING:
        code = US_STATE_MAPPING[state_name_lower]
        
        # Special handling for territory cities used as state names
        territory_cities = ['pago pago', 'pagopago', 'hagatna', 'agana', 'saipan', 'san juan', 'charlotte amalie', 'st. thomas', 'st thomas']
        if state_name_lower in territory_cities:
            return "XX"  # Mark as invalid
            
        return code
    
    # Try prefix matching for longer codes
    if len(state_code_upper) > 2:
        for valid_code in valid_state_codes:
            if state_code_upper.startswith(valid_code):
                return valid_code
    
    # Invalid state code
    return "XX"

def normalize_postal_code(postal_code):
    """
    Normalize postal code to valid format for FedEx API.
    
    Args:
        postal_code (str): Postal code to normalize
    
    Returns:
        str: Normalized postal code in proper format
    """
    if not postal_code:
        return ''
    
    # Remove non-alphanumeric characters
    postal_code = ''.join(c for c in postal_code if c.isalnum())
    
    # Handle overly long postal codes
    if len(postal_code) > 9:
        postal_code = postal_code[:9]
    
    # Format based on length
    if len(postal_code) >= 9:
        # Full ZIP+4 format
        postal_code = f"{postal_code[:5]}-{postal_code[5:9]}"
    elif len(postal_code) > 5:
        # Partial ZIP+4 - pad to 4 digits
        postal_code = f"{postal_code[:5]}-{postal_code[5:].ljust(4, '0')}"
    elif len(postal_code) < 5:
        # Short ZIP - pad with zeros
        postal_code = postal_code.zfill(5)
    
    return postal_code

# =============================================================================
# Address Data Validation and Normalization
# =============================================================================

def is_valid_address_for_validation(address_data):
    """
    Check if address has minimum required fields for FedEx validation.
    
    Args:
        address_data (dict): Address data to check
    
    Returns:
        bool: True if address has required fields, False otherwise
    """
    # Check for required fields
    has_street = bool(str(address_data.get('ship-address-1', '')).strip())
    has_city = bool(str(address_data.get('ship-city', '')).strip())
    has_state = bool(str(address_data.get('ship-state', '')).strip())
    has_postal = bool(str(address_data.get('ship-postal-code', '')).strip())
    
    # Check if state is valid (not marked as invalid with "XX")
    is_valid_state = str(address_data.get('ship-state', '')).strip() != "XX"
    
    if not (has_street and has_city and has_state and has_postal and is_valid_state):
        return False
    
    # Special validation for US territories
    state = str(address_data.get('ship-state', '')).strip().upper()
    city = str(address_data.get('ship-city', '')).strip().lower()
    
    # Check for American Samoa with incorrect state code
    if state == 'PA' and ('american samoa' in city or 'pago pago' in city):
        return False
    
    # Check for other territory mismatches
    territory_mapping = {
        'AS': ['american samoa', 'pago pago', 'pagopago'],
        'GU': ['guam', 'hagatna', 'agana'],
        'MP': ['northern mariana', 'saipan'],
        'PR': ['puerto rico', 'san juan'],
        'VI': ['virgin islands', 'st. thomas', 'st thomas', 'charlotte amalie']
    }
    
    for territory_code, territory_names in territory_mapping.items():
        if state != territory_code and any(name in city for name in territory_names):
            return False
    
    return True
