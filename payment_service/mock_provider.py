from dotenv import load_dotenv
import os
import requests
import time

load_dotenv()

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
PAYMENT_SERVICE_URL = os.getenv("PAYMENT_SERVICE_URL")

def process_card_payment(card_token):
    return card_token == "card_success"

def process_refund(refund_token):
    return refund_token == "refund_success"

def send_webhook(event_id, event, object_id):

    payload = {
        "event_id": event_id,
        "event": event,

    }

    event_type = event.split(".")[0]

    if event_type == "payment":
        payload["payment_id"] = object_id

    elif event_type == "refund":
        payload["refund_id"] = object_id

    else:
        return {"error": "Unsupported event type."}

    max_attempts = 3

    for attempt in range(1,max_attempts + 1):

        try:
            response = requests.post(
                f"{PAYMENT_SERVICE_URL}/webhooks/payment",
                headers={
                    "X-Webhook-Secret": WEBHOOK_SECRET
                },
                json=payload,
                timeout=5,
                allow_redirects=False
            )


            if response.status_code == 200:
                return {
                    "success": "Webhook event processed successfully.",
                    "status_code": response.status_code
                }

            if response.status_code in (500, 502, 503, 504):
                if attempt < max_attempts:
                    time.sleep(2 ** attempt)
                    continue

            return {
                "error": "Webhook event could not be processed.",
                "status_code": response.status_code
            }

        except requests.RequestException:

            if attempt == max_attempts:
                return {"error": "Service is unavailable."}

            time.sleep(2 ** attempt)
            continue




    