import os
import json
import logging
from flask import Flask, request, jsonify, render_template
from dotenv import load_dotenv
from amadeus import Client, ResponseError

# -------------------------------------------
# CONFIGURATION
# -------------------------------------------
load_dotenv()

AMADEUS_CLIENT_ID = os.getenv('AMADEUS_CLIENT_ID')
AMADEUS_CLIENT_SECRET = os.getenv('AMADEUS_CLIENT_SECRET')

if not AMADEUS_CLIENT_ID or not AMADEUS_CLIENT_SECRET:
    raise EnvironmentError("AMADEUS_CLIENT_ID or AMADEUS_CLIENT_SECRET are not set in your .env file.")

amadeus = Client(
    client_id=AMADEUS_CLIENT_ID,
    client_secret=AMADEUS_CLIENT_SECRET
)

app = Flask(__name__, template_folder='templates')

# Setup clean logging
logging.basicConfig(level=logging.INFO)

# -------------------------------------------
# CONSTANTS
# -------------------------------------------
EXCHANGE_RATE_EUR_TO_KSH = 150.50  # Example rate: 1 EUR = 150.50 KES


# -------------------------------------------
# HELPERS
# -------------------------------------------
def convert_to_ksh(amount_eur):
    """Convert EUR price to KSH using predefined rate."""
    try:
        amount_float = float(amount_eur)
        amount_ksh = amount_float * EXCHANGE_RATE_EUR_TO_KSH
        return f"{amount_ksh:,.2f} KSH"
    except ValueError:
        return f"N/A KSH (Error in conversion)"


def get_iata_code(city_name):
    """
    Converts a city or airport name (e.g., 'Nairobi', 'JKIA') to its IATA code ('NBO').
    Uses Amadeus API first, then falls back to a local dictionary if not found.
    """
    # Local fallback map for common airports (add more if needed)
    FALLBACK_IATA = {
        'nairobi': 'NBO',
        'mombasa': 'MBA',
        'kisumu': 'KIS',
        'eldoret': 'EDL',
        'malindi': 'MYD',
        'lamu': 'LAU'
    }

    try:
        # Clean input
        city_name_clean = city_name.strip().title()  # e.g. 'nairobi' -> 'Nairobi'

        # Try both city & airport subtypes
        response = amadeus.reference_data.locations.get(
            keyword=city_name_clean,
            subType='AIRPORT,CITY'
        )

        # If Amadeus finds a match
        if response.data and len(response.data) > 0:
            return response.data[0]['iataCode']

        # Fallback to local map
        code = FALLBACK_IATA.get(city_name.strip().lower())
        if code:
            app.logger.info(f"Used fallback IATA code for {city_name_clean}: {code}")
        return code

    except Exception as e:
        # Log and use fallback if available
        app.logger.error(f"Error fetching IATA code for {city_name}: {e}")
        return FALLBACK_IATA.get(city_name.strip().lower())



# -------------------------------------------
# ROUTES
# -------------------------------------------
@app.route('/')
def index():
    """Render main flight search page."""
    return render_template('index.html')


@app.route('/search_flights', methods=['POST'])
def search_flights():
    """Handle flight search request."""
    data = request.get_json()

    origin_input = data.get('origin')
    destination_input = data.get('destination')
    departureDate = data.get('departureDate')
    returnDate = data.get('returnDate')
    adults = data.get('adults', 1)

    # Convert city names to IATA codes
    origin = get_iata_code(origin_input) or origin_input
    destination = get_iata_code(destination_input) or destination_input

    if not all([origin, destination, departureDate]):
        return jsonify({
            'success': False,
            'error': 'Missing required fields: origin, destination, or departure date.'
        }), 400

    # Validate city lookup success
    if len(origin) != 3 or len(destination) != 3:
        return jsonify({
            'success': False,
            'error': 'Could not find matching airports for the provided cities.'
        }), 400

    try:
        params = {
            'originLocationCode': origin,
            'destinationLocationCode': destination,
            'departureDate': departureDate,
            'adults': adults,
            'max': 10
        }

        if returnDate:
            params['returnDate'] = returnDate

        app.logger.info(f"Searching flights with parameters: {params}")

        response = amadeus.shopping.flight_offers_search.get(**params)

        offers = []
        for offer in response.data:
            total_eur = offer['price']['total']
            price_ksh = convert_to_ksh(total_eur)

            segments = []
            itineraries = offer['itineraries']

            for itinerary in itineraries:
                duration_formatted = itinerary['duration'].replace('PT', '').replace('H', 'h ').replace('M', 'm')
                for segment in itinerary['segments']:
                    segments.append({
                        'departureTime': segment['departure']['at'].split('T')[1][:5],
                        'departureCity': segment['departure']['iataCode'],
                        'arrivalTime': segment['arrival']['at'].split('T')[1][:5],
                        'arrivalCity': segment['arrival']['iataCode'],
                        'duration': duration_formatted,
                        'airline': segment['carrierCode']
                    })

            offers.append({
                'offerId': offer['id'],
                'price': price_ksh,
                'segments': segments,
                # Keep raw structure (no json.dumps)
                'fullOfferData': offer
            })

        return jsonify({'success': True, 'offers': offers})

    except ResponseError as e:
        error_message = f"Amadeus API Error: {e.code}"
        try:
            response_data = json.loads(e.body)
            if 'errors' in response_data and response_data['errors']:
                error_message = response_data['errors'][0].get('detail', e.code)
        except Exception:
            pass
        app.logger.error(f"Amadeus API Error: {e.code} - {error_message}")
        return jsonify({'success': False, 'error': f'Flight search failed: {error_message}'}), 500

    except Exception as e:
        app.logger.error(f"Internal Server Error: {e}")
        return jsonify({'success': False, 'error': 'An internal server error occurred.'}), 500


@app.route('/confirm_price', methods=['POST'])
def confirm_price():
    data = request.get_json()
    flight_offer = data.get('fullOfferData')

    # 💡 ENHANCED FIX: Robustly handle potential double JSON encoding from the frontend
    try:
        # Loop to handle recursive string/JSON loading
        while isinstance(flight_offer, str):
            app.logger.debug("Attempting to load flight_offer from string...")
            flight_offer = json.loads(flight_offer)
        
        # After loading, ensure it's a dictionary
        if not isinstance(flight_offer, dict):
            raise ValueError("Data is not a valid dictionary after parsing.")
            
        # ⚠️ CRUCIAL DEBUG LOGGING: Log the Offer ID and a key part of the structure
        # If this log shows the ID but is missing 'travelerPricings', the corruption happens
        # BEFORE it reaches the server, likely in the client.
        app.logger.info(f"Received and parsed flight_offer ID: {flight_offer.get('id', 'MISSING ID')}")
        if 'travelerPricings' not in flight_offer:
             app.logger.error("The critical 'travelerPricings' key is missing in the offer!")
             # Raise a specific error to catch this validation failure
             raise ValueError("The flight offer is incomplete (missing traveler data).")

    except Exception as e:
        app.logger.error(f"Error parsing/validating flight_offer data: {e}")
        # Return the original error message now that we know it's a data format problem
        return jsonify({'success': False, 'error': 'Invalid flight offer format.'}), 400

    if not flight_offer or not isinstance(flight_offer, dict):
        return jsonify({'success': False, 'error': 'Missing or invalid flight offer data.'}), 400

    try:
        amadeus.client.get_access_token()
        app.logger.info("Amadeus client token checked/refreshed successfully.")

        # ✅ Correct structure for Flight Offers Pricing API
        pricing_request_body = {
            "data": {
                "type": "flight-offers-pricing",
                "flightOffers": [flight_offer]
            }
        }

        app.logger.info(f"Confirming price for offer ID: {flight_offer.get('id', 'Unknown ID')}")
        
        # ✅ Pass the Python dictionary directly
        response = amadeus.shopping.flight_offers.pricing.post(pricing_request_body)

        response_data = response.data
        
        if isinstance(response_data, dict) and 'flightOffers' in response_data:
            confirmed_offer = response_data['flightOffers'][0]
        else:
            app.logger.error(f"Amadeus API returned an unexpected successful structure: {response_data}")
            return jsonify({'success': False, 'error': 'Received unexpected data from pricing API.'}), 500

        confirmed_total_eur = confirmed_offer['price']['total']
        final_price_ksh = convert_to_ksh(confirmed_total_eur) 

        return jsonify({'success': True, 'confirmedPrice': final_price_ksh})

    except ResponseError as e:
        # Detailed Amadeus API error handling (Kept for robustness)
        error_message = f"Amadeus API Error: {e.code}"
        try:
            response_data = json.loads(e.body)
            # Log the detailed error from Amadeus
            if 'errors' in response_data and response_data['errors']:
                first_error = response_data['errors'][0]
                error_message = first_error.get('detail', first_error.get('title', f"Code {e.code}"))
                app.logger.error(f"Amadeus detailed error: {error_message}")
        except Exception:
            pass

        app.logger.error(f"Amadeus API Pricing Error: {e.code} - {error_message}")
        return jsonify({'success': False, 'error': f'Price confirmation failed: {error_message}'}), 500

    except Exception as e:
        app.logger.error(f"Internal Server Error during pricing: {e}")
        return jsonify({'success': False, 'error': 'An internal server error occurred during price confirmation.'}), 500