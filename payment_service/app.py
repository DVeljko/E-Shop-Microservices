from flask import Flask, request, jsonify
from models import db , Payment, Refund, RefundItem, WebhookEvent
from flask_migrate import Migrate
from flask_jwt_extended import get_jwt_identity, jwt_required, JWTManager, get_jwt
import requests
import os
from dotenv import load_dotenv
from decimal import Decimal, InvalidOperation
from sqlalchemy.exc import SQLAlchemyError, IntegrityError
from sqlalchemy import text, func
import hashlib
import uuid

from mock_provider import process_card_payment, process_refund, send_webhook

load_dotenv()


app = Flask(__name__)

AUTH_SERVICE_URL = os.getenv("AUTH_SERVICE_URL")
ORDER_SERVICE_URL = os.getenv("ORDER_SERVICE_URL")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
ORDER_SERVICE_KEY = os.getenv("ORDER_SERVICE_KEY")

app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///payment.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config["JWT_SECRET_KEY"] = os.getenv("JWT_SECRET_KEY")

db.init_app(app)
migrate = Migrate(app , db)
jwt = JWTManager(app)

def check_token_with_auth():
    try:
        response = requests.get(
            f"{AUTH_SERVICE_URL}/validate-token",
            headers={
                "Authorization": request.headers.get("Authorization", ""),
            },
            timeout=5,
            allow_redirects=False
        )
    except requests.RequestException:
        return jsonify({"error": "Authentication service is unavailable."}), 503

    if response.status_code in (401,403,422):
        return jsonify({"error": "Access token is not accepted."}), response.status_code

    if response.status_code != 200:
        return jsonify({"error": "Could not verify access token."}), 503

    return None

def hash_guest_token(guest_token):
    return hashlib.sha256(guest_token.encode("utf-8")).hexdigest()

def money_to_cents(value):

    amount = Decimal(str(value))

    if not amount.is_finite() or amount < 0:
        raise ValueError("Invalid amount.")

    if amount > Decimal("99999999.99"):
        raise ValueError("Amount is too large.")

    cents = amount * 100

    if cents != cents.to_integral_value():
        raise ValueError("Invalid decimal precision.")

    return int(cents)


@app.route("/payments", methods=['POST'])
@jwt_required(optional=True)
def payment_request():

    user_id = get_jwt_identity()

    if user_id is not None:
        auth_error = check_token_with_auth()
        if auth_error is not None:
            return auth_error

        user_id = int(user_id)

    payment_data = request.get_json(silent=True)

    if not isinstance(payment_data, dict):
        return jsonify({"error": "JSON body needs to be an object."}), 400

    if "order_id" not in payment_data:
        return jsonify({"error": "Order_id is required."}), 400

    order_id = payment_data.get("order_id")

    if not isinstance(order_id, int) or isinstance(order_id, bool):
        return jsonify({"error": "Order id needs to be an integer and not boolean."}), 400

    if order_id <= 0:
        return jsonify({"error": "Order ID must be greater than zero."}), 400

    guest_token = request.cookies.get("guest_token", "")

    if user_id is None and not guest_token:
        return jsonify({"error": "Guest token is required."}), 401

    try:
        order_response = requests.get(
            f"{ORDER_SERVICE_URL}/orders/{order_id}",
            headers={
                "Authorization": request.headers.get("Authorization", "")
            },
            cookies={"guest_token": guest_token},
            timeout=5,
            allow_redirects=False
        )

    except requests.RequestException:
        return jsonify({"error": "Service is unavailable."}), 503

    if order_response.status_code >= 500:
        return jsonify({"error": "Order service encountered an error."}), 502

    if order_response.status_code != 200:
        try:
            return jsonify(order_response.json()), order_response.status_code
        except ValueError:
            return jsonify({"error": "Invalid order service response."}), 502

    try:
        order_data = order_response.json()
    except ValueError:
        return jsonify({"error": "Invalid order service response."}), 502

    
    if not isinstance(order_data, dict):
        return jsonify({"error": "Invalid order data."}), 502

    order_status = order_data.get("order_status")

    if order_status != "awaiting_payment":
        return jsonify({"error": "Order cannot be paid in its current status."}), 409

    if "price" not in order_data:
        return jsonify({"error": "Order price is missing."}), 502

    amount = order_data.get("price")

    try:
        amount = Decimal(str(amount))
    except InvalidOperation:
        return jsonify({"error": "Invalid order price."}), 502

    if not amount.is_finite() or amount < 0:
        return jsonify({"error": "Invalid order price."}), 502

    payment_exists = db.session.scalar(db.select(Payment).where(Payment.order_id == order_id, Payment.status.in_(["pending", "succeeded"])))

    if payment_exists:
        return jsonify({"error": "A pending or successful payment already exists for this order."}), 409


    payment = Payment(
        order_id=order_id,
        user_id=user_id,
        guest_token_hash=(hash_guest_token(guest_token) if user_id is None else None),
        amount=amount,
        status="pending"
    )

    try:
        db.session.add(payment)
        db.session.commit()
    except IntegrityError as e:
        db.session.rollback()
        if "UNIQUE constraint failed: payment.order_id" in str(e.orig):
            return jsonify({"error": "A pending or successful payment already exists for this order."}), 409

        return jsonify({"error": "Could not create payment."}), 500
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Could not create payment."}), 500

    return jsonify({
        "success": "Payment has been created successfully.",
        "payment_id": payment.id,
        "order_id": payment.order_id,
        "amount": str(payment.amount),
        "status": payment.status
    }), 201

@app.route("/payments/<int:payment_id>/process", methods=["POST"])
@jwt_required(optional=True)
def payment_process(payment_id):

    user_id = get_jwt_identity()
    if user_id is not None:
        auth_error = check_token_with_auth()
        if auth_error is not None:
            return auth_error

        user_id = int(user_id)

    guest_token = request.cookies.get("guest_token")

    if user_id is None and not guest_token:
        return jsonify({"error": "Guest token is required."}), 401

    if user_id is not None:
        payment_exists = db.session.scalar(db.select(Payment).where(Payment.id == payment_id, Payment.user_id == user_id))

    else:
        payment_exists = db.session.scalar(db.select(Payment).where(Payment.id == payment_id, Payment.guest_token_hash == hash_guest_token(guest_token), Payment.user_id.is_(None)))
    if not payment_exists:
        return jsonify({"error": "Payment not found."}), 404

    try:
        order_response = requests.get(
            f"{ORDER_SERVICE_URL}/orders/{payment_exists.order_id}",
            headers={
                "Authorization": request.headers.get("Authorization", "")
            },
            cookies={
                "guest_token": request.cookies.get("guest_token", "")
            },
            timeout=5,
            allow_redirects=False
        )

    except requests.RequestException:
        return jsonify({"error": "Service is unavailable."}), 503

    if order_response.status_code >= 500:
        return jsonify({
            "error": "Order service encountered an error."
        }), 502

    try:
        order_data = order_response.json()
    except ValueError:
        return jsonify({
            "error": "Invalid order service response."
        }), 502

    if not isinstance(order_data, dict):
        return jsonify({"error": "Invalid order data."}), 502

    if order_response.status_code != 200:
        return jsonify(order_data), order_response.status_code


    order_status = order_data.get("order_status")
    if order_status != "awaiting_payment":
        return jsonify({"error": "Order cannot be paid in its current status."}), 409

    if payment_exists.status != "pending":
        return jsonify({"error": "Payment cannot be processed in its current status."}), 409

    data = request.get_json(silent=True)

    if not isinstance(data , dict):
        return jsonify({"error": "JSON body must be an object."}), 400

    card_token = data.get("card_token")
    if not isinstance(card_token, str) or not card_token.strip():
        return jsonify({"error": "Card token must be a non-empty string."}), 400
    
    try:
        db.session.rollback()
        db.session.execute(text("BEGIN IMMEDIATE"))

        if user_id is not None:
            owner_condition = Payment.user_id == user_id
        else:
            owner_condition = ((Payment.guest_token_hash == hash_guest_token(guest_token)) & (Payment.user_id.is_(None)))

        payment_exists = db.session.scalar(db.select(Payment).where(Payment.id == payment_id,owner_condition))

        if not payment_exists:
            db.session.rollback()
            return jsonify({"error": "Payment not found."}), 404

        if payment_exists.status != "pending":
            db.session.rollback()
            return jsonify({"error": "Payment cannot be processed in its current status."}), 409
        
        if payment_exists.provider_event_id is None:

            if process_card_payment(card_token):
                payment_exists.provider_event_type = "payment.succeeded"
            else:
                payment_exists.provider_event_type = "payment.failed"

            payment_exists.provider_event_id = str(uuid.uuid4())

        event_id = payment_exists.provider_event_id
        event = payment_exists.provider_event_type

        db.session.commit()


    except (SQLAlchemyError, InvalidOperation, ValueError):
        db.session.rollback()
        return jsonify({"error": "Could not process payment."}), 500

    webhook_response = send_webhook(event_id, event, payment_id)

    if "error" in webhook_response:
        return jsonify({"error": "Payment event could not be delivered."}), 502

    try:
        db.session.refresh(payment_exists)
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Could not retrieve payment status."}), 500

    return jsonify({
        "payment_id": payment_exists.id,
        "order_id": payment_exists.order_id,
        "amount": str(payment_exists.amount),
        "status": payment_exists.status
    }), 200

@app.route("/payments/<int:payment_id>", methods=['GET'])
@jwt_required(optional=True)
def show_payment_status(payment_id):

    user_id = get_jwt_identity()
    if user_id is not None:
        auth_error = check_token_with_auth()
        if auth_error is not None:
            return auth_error

        user_id = int(user_id)

    guest_token = request.cookies.get("guest_token")

    if user_id is None and not guest_token:
        return jsonify({"error": "Guest token is required."}), 401

    if user_id is not None:
        payment_exists = db.session.scalar(db.select(Payment).where(Payment.id == payment_id, Payment.user_id == user_id))

    else:
        payment_exists = db.session.scalar(db.select(Payment).where(Payment.id == payment_id, Payment.user_id.is_(None), Payment.guest_token_hash == hash_guest_token(guest_token)))

    if not payment_exists:
        return jsonify({"error": "Payment not found."}), 404


    return jsonify({
        "payment_id": payment_exists.id,
        "order_id": payment_exists.order_id,
        "amount": str(payment_exists.amount),
        "status": payment_exists.status,
        "date": payment_exists.date.isoformat()
    }), 200

        
@app.route("/payments/<int:payment_id>/refund", methods=["POST"])
@jwt_required(optional=True)
def refund_payment(payment_id):

    # 1. Autentifikacija korisnika

    user_id = get_jwt_identity()

    if user_id is not None:
        auth_error = check_token_with_auth()

        if auth_error is not None:
            return auth_error

        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid token identity."}), 401

    guest_token = request.cookies.get("guest_token", "")

    if user_id is None and not guest_token:
        return jsonify({"error": "Guest token is required."}), 401

    if user_id is not None:
        owner_condition = Payment.user_id == user_id
    else:
        owner_condition = (
            Payment.user_id.is_(None) &
            (Payment.guest_token_hash == hash_guest_token(guest_token))
        )

    # 2. Pronalaženje plaćanja

    try:
        payment_exists = db.session.scalar(
            db.select(Payment).where(
                Payment.id == payment_id,
                owner_condition
            )
        )

        if not payment_exists:
            return jsonify({"error": "Payment not found."}), 404

        order_id = payment_exists.order_id

        db.session.rollback()

    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Could not retrieve payment."}), 500

    # 3. Komunikacija sa Order Service-om

    try:
        response = requests.get(
            f"{ORDER_SERVICE_URL}/orders/{order_id}",
            headers={
                "Authorization": request.headers.get("Authorization", "")
            },
            cookies={
                "guest_token": guest_token
            },
            timeout=5,
            allow_redirects=False
        )

    except requests.RequestException:
        return jsonify({
            "error": "Order service is unavailable."
        }), 503

    if response.status_code == 404:
        return jsonify({"error": "Order not found."}), 404

    if response.status_code in (401, 403, 422):
        return jsonify({
            "error": "Order access denied."
        }), response.status_code

    if response.status_code >= 500:
        return jsonify({
            "error": "Order service encountered an error."
        }), 502

    if response.status_code != 200:
        return jsonify({
            "error": "Unexpected order service response."
        }), 502

    # 4. Validacija odgovora Order Service-a

    try:
        order_data = response.json()
    except ValueError:
        return jsonify({
            "error": "Invalid order service response."
        }), 502

    if not isinstance(order_data, dict):
        return jsonify({"error": "Invalid order data."}), 502

    if order_data.get("id") != order_id:
        return jsonify({"error": "Invalid order ID."}), 502

    order_items = order_data.get("items")

    if not isinstance(order_items, list) or not order_items:
        return jsonify({"error": "Invalid order items."}), 502

    # 5. Validacija korisničkog zahteva

    refund_data = request.get_json(silent=True)

    if not isinstance(refund_data, dict):
        return jsonify({
            "error": "JSON body must be an object."
        }), 400

    items = refund_data.get("items")

    if not isinstance(items, list) or not items:
        return jsonify({
            "error": "Items must be a non-empty list."
        }), 400

    reason = refund_data.get("reason")

    if not isinstance(reason, str) or not reason.strip():
        return jsonify({
            "error": "Reason must be a non-empty string."
        }), 400

    reason = reason.strip()

    requested_items = {}

    for item in items:

        if not isinstance(item, dict):
            return jsonify({"error": "Each item must be an object."}), 400

        order_item_id = item.get("order_item_id")
        quantity = item.get("quantity")

        if (not isinstance(order_item_id, int)or isinstance(order_item_id, bool)or order_item_id <= 0):
            return jsonify({"error": "Order item ID must be a positive integer."}), 400

        if (not isinstance(quantity, int)or isinstance(quantity, bool)or quantity <= 0):
            return jsonify({"error": "Quantity must be a positive integer."}), 400

        if order_item_id in requested_items:
            return jsonify({"error": "Duplicate order item ID."}), 400

        requested_items[order_item_id] = quantity

    # 6. Priprema originalnih stavki narudžbine

    original_items = {}
    original_total = 0

    try:
        order_price = money_to_cents(order_data.get("price"))

        for item in order_items:

            if not isinstance(item, dict):
                raise ValueError("Invalid order item.")

            item_id = item.get("order_item_id")
            quantity = item.get("quantity")

            if type(item_id) is not int or item_id <= 0:
                raise ValueError("Invalid order item ID.")

            if type(quantity) is not int or quantity <= 0:
                raise ValueError("Invalid order item quantity.")

            if item_id in original_items:
                raise ValueError("Duplicate order item.")

            unit_price = money_to_cents(item.get("unit_price"))

            if unit_price <= 0:
                raise ValueError("Invalid unit price.")

            subtotal = unit_price * quantity

            original_items[item_id] = {
                "quantity": quantity,
                "subtotal": subtotal
            }

            original_total += subtotal

    except (InvalidOperation, ValueError, TypeError):
        return jsonify({"error": "Invalid order item data."}), 502

    if original_total <= 0 or order_price > original_total:
        return jsonify({"error": "Invalid order total."}), 502

    # 7. Provera da li tražene stavke pripadaju narudžbini

    for item_id, quantity in requested_items.items():

        if item_id not in original_items:
            return jsonify({
                "error": "Order item not found.",
                "order_item_id": item_id
            }), 404

        if quantity > original_items[item_id]["quantity"]:
            return jsonify({
                "error": "Requested quantity exceeds purchased quantity.",
                "order_item_id": item_id
            }), 409

    # 8. Raspodela plaćenog iznosa po stavkama
    # Uzimamo u obzir eventualni popust.

    cumulative_subtotal = 0
    allocated_amount = 0

    for item_id in sorted(original_items):

        original_item = original_items[item_id]

        cumulative_subtotal += original_item["subtotal"]

        cumulative_amount = (
            2 * order_price * cumulative_subtotal + original_total
        ) // (2 * original_total)

        original_item["paid_amount"] = (
            cumulative_amount - allocated_amount
        )

        allocated_amount = cumulative_amount

    # 9. Početak transakcije i zaštita od istovremenih zahteva

    try:
        db.session.execute(text("BEGIN IMMEDIATE"))

        payment_exists = db.session.scalar(
            db.select(Payment).where(
                Payment.id == payment_id,
                owner_condition,
                Payment.order_id == order_id
            )
        )

        if not payment_exists:
            db.session.rollback()
            return jsonify({"error": "Payment not found."}), 404

        if payment_exists.status != "succeeded":
            db.session.rollback()
            return jsonify({
                "error": "Only successful payments can be refunded."
            }), 409

        payment_amount = money_to_cents(payment_exists.amount)

        if payment_amount != order_price:
            db.session.rollback()
            return jsonify({
                "error": "Payment amount does not match order price."
            }), 409

        # 10. Preuzimanje prethodnih refundacija

        previous_items = db.session.execute(
            db.select(
                RefundItem.order_item_id,
                RefundItem.quantity,
                RefundItem.amount
            )
            .join(Refund, Refund.id == RefundItem.refund_id)
            .where(
                Refund.payment_id == payment_id,
                Refund.status.in_(["pending", "succeeded"])
            )
        ).all()

        refunded_items = {}

        for item_id, quantity, amount in previous_items:

            if item_id not in refunded_items:
                refunded_items[item_id] = {
                    "quantity": 0,
                    "amount": 0
                }

            refunded_items[item_id]["quantity"] += quantity

            refunded_items[item_id]["amount"] += (
                money_to_cents(amount)
            )

        # 11. Provera preostalih količina i računanje refundacije

        total_refund = 0
        validated_items = []

        for item_id, quantity in requested_items.items():

            original_item = original_items[item_id]

            purchased_quantity = original_item["quantity"]

            previous = refunded_items.get(item_id,{"quantity": 0, "amount": 0})

            remaining_quantity = (
                purchased_quantity - previous["quantity"]
            )

            if quantity > remaining_quantity:
                db.session.rollback()
                return jsonify({
                    "error": "Requested quantity exceeds refundable quantity.",
                    "order_item_id": item_id,
                    "remaining_quantity": remaining_quantity
                }), 409

            # Raspodela cene po komadima bez gubitka centi

            unit_amount, extra_cents = divmod(original_item["paid_amount"],purchased_quantity)

            used_extra_cents = (previous["amount"]- unit_amount * previous["quantity"])

            if not 0 <= used_extra_cents <= min(extra_cents, previous["quantity"]) or (extra_cents - used_extra_cents > remaining_quantity):
                db.session.rollback()
                return jsonify({
                    "error": "Existing refund data is inconsistent."
                }), 500

            remaining_extra_cents = extra_cents - used_extra_cents

            item_refund = (unit_amount * quantity+ min(quantity, remaining_extra_cents))

            total_refund += item_refund

            validated_items.append({
                "order_item_id": item_id,
                "quantity": quantity,
                "amount": item_refund
            })

        # 12. Provera ukupnog iznosa refundacije

        previous_refund_amount = db.session.scalar(
            db.select(
                func.coalesce(func.sum(Refund.amount), 0)
            ).where(
                Refund.payment_id == payment_id,
                Refund.status.in_(["pending", "succeeded"])
            )
        )

        remaining_amount = (
            payment_amount - money_to_cents(previous_refund_amount)
        )

        if total_refund <= 0:
            db.session.rollback()
            return jsonify({
                "error": "Refund amount must be greater than zero."
            }), 409

        if total_refund > remaining_amount:
            db.session.rollback()
            return jsonify({
                "error": "Refund exceeds the remaining refundable amount."
            }), 409

        # 13. Kreiranje Refund objekta

        refund = Refund(
            payment_id=payment_id,
            amount=Decimal(total_refund).scaleb(-2),
            reason=reason,
            status="pending"
        )

        db.session.add(refund)
        db.session.flush()

        refund_id = refund.id

        # 14. Kreiranje RefundItem objekata

        for item in validated_items:

            refund_item = RefundItem(
                refund_id=refund_id,
                order_item_id=item["order_item_id"],
                quantity=item["quantity"],
                amount=Decimal(item["amount"]).scaleb(-2)
            )

            db.session.add(refund_item)

        db.session.commit()

    except (SQLAlchemyError, InvalidOperation, ValueError):
        db.session.rollback()
        return jsonify({
            "error": "Could not create refund request."
        }), 500

    # 15. Povratni odgovor

    return jsonify({
        "success": "Refund request has been created successfully.",
        "refund_id": refund_id,
        "payment_id": payment_id,
        "amount": str(Decimal(total_refund).scaleb(-2)),
        "status": "pending",
        "items": [
            {
                "order_item_id": item["order_item_id"],
                "quantity": item["quantity"],
                "amount": str(Decimal(item["amount"]).scaleb(-2))
            }
            for item in validated_items
        ]
    }), 201

@app.route("/payments", methods=['GET'])
@jwt_required(optional=True)
def get_payment_history():

    user_id = get_jwt_identity()

    if user_id is not None:
        auth_error = check_token_with_auth()
        if auth_error is not None:
            return auth_error

        user_id = int(user_id)

    guest_token = request.cookies.get("guest_token")

    if user_id is None and not guest_token:
        return jsonify({"error": "Guest token is required."}), 401

    if user_id is not None:
        payment_exists = db.session.scalars(db.select(Payment).where(Payment.user_id == user_id).order_by(Payment.date.desc())).all()
    else:
        payment_exists = db.session.scalars(db.select(Payment).where(Payment.guest_token_hash == hash_guest_token(guest_token), Payment.user_id.is_(None)).order_by(Payment.date.desc())).all()

    payment_history = []

    for payment in payment_exists:
        payment_history.append(
            {   
                "payment_id": payment.id,
                "order_id": payment.order_id,
                "amount": str(payment.amount),
                "date": payment.date.isoformat(),
                "status": payment.status

            }
        )

    return jsonify(payment_history), 200

@app.route("/payments/<int:payment_id>/refunds")
@jwt_required(optional=True)
def get_refund_history(payment_id):

    user_id = get_jwt_identity()

    if user_id is not None:
        auth_error = check_token_with_auth()
        if auth_error is not None:
            return auth_error

        user_id = int(user_id)

    guest_token = request.cookies.get("guest_token")

    if user_id is None and not guest_token:
        return jsonify({"error": "Guest token is required."}), 401

    if user_id is not None:
        payment_exists = db.session.scalar(db.select(Payment).where(Payment.id == payment_id, Payment.user_id == user_id))
    else:
        payment_exists = db.session.scalar(db.select(Payment).where(Payment.id == payment_id, Payment.guest_token_hash == hash_guest_token(guest_token), Payment.user_id.is_(None)))

    if not payment_exists:
        return jsonify({"error": "Payment not found."}), 404
    
    refund_exists = db.session.scalars(db.select(Refund).where(Refund.payment_id == payment_exists.id).order_by(Refund.id.desc())).all()

    refund_history = []

    for refund in refund_exists:

        refund_items = db.session.scalars(
            db.select(RefundItem).where(
                RefundItem.refund_id == refund.id
            )
        ).all()

        items = []

        for item in refund_items:
            items.append({
                "order_item_id": item.order_item_id,
                "quantity": item.quantity,
                "amount": str(item.amount)
            })

        refund_history.append({
            "refund_id": refund.id,
            "payment_id": refund.payment_id,
            "status": refund.status,
            "items": items
        })

    return jsonify(refund_history), 200

@app.route("/refunds/<int:refund_id>/process", methods=['POST'])
@jwt_required()
def refund_process(refund_id):

    user_id = get_jwt_identity()
    if user_id is not None:
        auth_error = check_token_with_auth()
        if auth_error is not None:
            return auth_error

        user_id = int(user_id)

    claim = get_jwt()
    role = claim.get("role")

    if role != "admin":
        return jsonify({"error": "Only admin can access."}), 403

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "JSON body must be an object."}), 400   
     
    refund_token = data.get("refund_token")

    if not isinstance(refund_token, str) or not refund_token.strip():
        return jsonify({"error": "Refund token must be a non-empty string."}), 400

    try:
        db.session.execute(text("BEGIN IMMEDIATE"))
        refund_exists = db.session.scalar(db.select(Refund).where(Refund.id == refund_id))

        if not refund_exists:
            db.session.rollback()
            return jsonify({"error": "Refund not found."}), 404

        if refund_exists.status != "pending":
            db.session.rollback()
            return jsonify({"error": "Refund cannot be processed in its current status."}), 409


        if refund_exists.provider_event_id is None:

            if process_refund(refund_token):
                refund_exists.provider_event_type = "refund.succeeded"
            else:
                refund_exists.provider_event_type = "refund.failed"

            refund_exists.provider_event_id = str(uuid.uuid4())

        event_id = refund_exists.provider_event_id
        event = refund_exists.provider_event_type

        db.session.commit()

    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Could not create refund request."}), 500

    webhook_response = send_webhook(event_id=event_id,event=event,object_id=refund_id)

    if "error" in webhook_response:
        return jsonify({"error": "Refund event could not be delivered."}), 502

    try:
        db.session.refresh(refund_exists)
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Could not process refund."}), 500

    return jsonify({
        "refund_id": refund_exists.id,
        "payment_id": refund_exists.payment_id,
        "amount": str(refund_exists.amount),
        "status": refund_exists.status
    }), 200


@app.route("/webhooks/payment", methods=["POST"])
def payment_webhook():  

    webhook_secret = request.headers.get("X-Webhook-Secret")

    if not WEBHOOK_SECRET or webhook_secret != WEBHOOK_SECRET:
        return jsonify({"error": "Invalid webhook secret."}), 401

    data = request.get_json(silent=True)

    if not isinstance(data , dict):
        return jsonify({"error": "JSON body must be an object."}), 400

    event_id = data.get("event_id")

    if not isinstance(event_id, str) or not event_id.strip():
        return jsonify({"error": "Event ID must be a non-empty string."}), 400

    allowed_events = [
        "payment.succeeded",
        "payment.failed",
        "refund.succeeded",
        "refund.failed"
    ]

    event = data.get("event")

    if event not in allowed_events:
        return jsonify({"error": "Unsupported event type."}), 400

    try:
        db.session.execute(text("BEGIN IMMEDIATE"))

        if event in ("payment.succeeded", "payment.failed"):

            payment_id = data.get("payment_id")

            if not isinstance(payment_id, int) or isinstance(payment_id, bool) or payment_id <= 0:
                db.session.rollback()
                return jsonify({"error": "Payment ID must be a positive integer."}), 400


            payment_exists = db.session.scalar(db.select(Payment).where(Payment.id == payment_id))


        elif event in ("refund.succeeded", "refund.failed"):

            refund_id = data.get("refund_id")

            if not isinstance(refund_id, int) or isinstance(refund_id, bool) or refund_id <= 0:
                db.session.rollback()
                return jsonify({"error": "Refund ID must be a positive integer."}), 400

            refund_exists = db.session.scalar(db.select(Refund).where(Refund.id == refund_id))


        webhook_event_exists = db.session.scalar(db.select(WebhookEvent).where(WebhookEvent.event_id == event_id))

        if not webhook_event_exists:
            webhook_event_exists = WebhookEvent(
                event_id = event_id,
                event_type = event,
                payload = data,
                status = "pending",
                attempts = 0
            )

            db.session.add(webhook_event_exists)
            

        if webhook_event_exists.payload != data:
            db.session.rollback()
            return jsonify({"error": "Event ID already exists with a different payload."}), 409

        if webhook_event_exists.status == "processed":
            db.session.rollback()
            return jsonify({"message": "Webhook event already processed."}), 200

        webhook_event_exists.attempts += 1

        event_type, new_status = event.split(".")

        if event_type == "payment":

            if not payment_exists:
                webhook_event_exists.status = "failed"
                db.session.commit()
                return jsonify({"error": "Payment not found."}), 404

            if payment_exists.status != new_status:

                if payment_exists.status != "pending":
                    webhook_event_exists.status = "failed"
                    db.session.commit()
                    return jsonify({"error": "Only pending payments can change status."}), 409

                payment_exists.status = new_status
            

        elif event_type == "refund":

            if not refund_exists:
                webhook_event_exists.status = "failed"
                db.session.commit()
                return jsonify({"error": "Refund not found."}), 404

            if refund_exists.status == new_status:
                webhook_event_exists.status = "processed"
                db.session.commit()
                return jsonify({"error": "Refund already has this status."}), 200

            if refund_exists.status != "pending":
                webhook_event_exists.status = "failed"
                db.session.commit()
                return jsonify({"error": "Only pending refunds can change status."}), 409
            
            refund_exists.status = new_status

        if event == "payment.succeeded":

            order_id = payment_exists.order_id
            webhook_event_exists.status = "pending"

            db.session.commit()

            try:
                order_response = requests.patch(
                    f"{ORDER_SERVICE_URL}/internal/orders/{order_id}/payment-status",
                    headers={
                        "X-Order-Service-Key": ORDER_SERVICE_KEY
                    },
                    json={
                        "payment_status": "succeeded"
                    },
                    timeout=15
                )

            except requests.RequestException:
                return jsonify({"error": "Order service is unavailable."}), 503

            if order_response.status_code != 200:
                return jsonify({"error": "Failed to update order payment status."}), 502

        webhook_event_exists.status = "processed"
        db.session.commit()

        return jsonify({"message": "Webhook event processed successfully."}), 200

    except SQLAlchemyError as e:
        db.session.rollback()
        print(e, flush=True)
        return jsonify({"error": "An error occurred while processing the webhook event."}), 500


@app.cli.command("retry-webhooks")
def retry_webhooks():

    try:
        payments = db.session.execute(
            db.select(
                Payment.id,
                Payment.provider_event_id,
                Payment.provider_event_type
            ).where(
                Payment.status == "pending",
                Payment.provider_event_id.is_not(None),
                Payment.provider_event_type.is_not(None)
            )
        ).all()

        refunds = db.session.execute(
            db.select(
                Refund.id,
                Refund.provider_event_id,
                Refund.provider_event_type
            ).where(
                Refund.status == "pending",
                Refund.provider_event_id.is_not(None),
                Refund.provider_event_type.is_not(None)
            )
        ).all()

    except SQLAlchemyError:
        db.session.rollback()
        print("Could not retrieve pending webhook events.")
        return

    db.session.rollback()

    if not payments and not refunds:
        print("No pending webhook events found.")
        return

    for payment in payments:

        webhook_response = send_webhook(
            payment.provider_event_id,
            payment.provider_event_type,
            payment.id
        )

        if "error" in webhook_response:
            print(f"Payment {payment.id}: Webhook delivery failed.")
        else:
            print(f"Payment {payment.id}: Webhook delivered successfully.")

    for refund in refunds:

        webhook_response = send_webhook(
            refund.provider_event_id,
            refund.provider_event_type,
            refund.id
        )

        if "error" in webhook_response:
            print(f"Refund {refund.id}: Webhook delivery failed.")
        else:
            print(f"Refund {refund.id}: Webhook delivered successfully.")




if __name__ == "__main__":
    app.run(debug=True, port=5009, host="0.0.0.0")