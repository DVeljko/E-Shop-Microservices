from flask import Flask, request, jsonify
from flask_migrate import Migrate
from models import db, Order, OrderItems
from flask_jwt_extended import get_jwt_identity, jwt_required, JWTManager, get_jwt
from dotenv import load_dotenv
import os
import requests
from decimal import Decimal, InvalidOperation
from uuid import uuid4
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy import update
from datetime import datetime, timedelta


load_dotenv()

app = Flask(__name__)

app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///order.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["JWT_SECRET_KEY"] = os.getenv("JWT_SECRET_KEY")

db.init_app(app)
migrate = Migrate(app, db)
jwt = JWTManager(app)

AUTH_SERVICE_URL = os.getenv("AUTH_SERVICE_URL")
SHOPPING_CART_SERVICE_URL = os.getenv("SHOPPING_CART_SERVICE_URL")
INVENTORY_SERVICE_URL = os.getenv("INVENTORY_SERVICE_URL")
INVENTORY_SERVICE_KEY = os.getenv("INVENTORY_SERVICE_KEY")
SHIPPING_SERVICE_KEY = os.getenv("SHIPPING_SERVICE_KEY")
ORDER_SERVICE_KEY = os.getenv("ORDER_SERVICE_KEY")
SHIPPING_SERVICE_URL = os.getenv("SHIPPING_SERVICE_URL")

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

def release_inventory_reservations(reservation_ids):
    failed_ids = []

    for reservation_id in reservation_ids:
        try:
            response = requests.post(
                f"{INVENTORY_SERVICE_URL}/inventory/reservations/{reservation_id}/release",
                headers={
                    "X-Service-Key": INVENTORY_SERVICE_KEY
                },
                timeout=5,
                allow_redirects=False
            )
        except requests.RequestException:
            failed_ids.append(reservation_id)
            continue

        if response.status_code != 200:
            failed_ids.append(reservation_id)

    return failed_ids

@app.route("/orders", methods=["POST"])
@jwt_required(optional=True)
def create_order():

    user_id = get_jwt_identity()

    if user_id is not None:
        auth_error = check_token_with_auth()

        if auth_error is not None:
            return auth_error

        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid token identity."}), 401

    guest_token = None

    if user_id is None:
        guest_token = request.cookies.get("guest_token")

        if not guest_token:
            return jsonify({
                "error": "Guest token is required."
            }), 401

    # Podaci koje korisnik šalje Order servisu.
    order_data = request.get_json(silent=True)

    if not isinstance(order_data, dict):
        return jsonify({"error": "JSON body must be an object."}), 400

    allowed_methods = {
        "free": Decimal("0"),
        "standard": Decimal("5"),
        "express": Decimal("15")
    }

    if "shipping_method" not in order_data:
        return jsonify({"error": "Shipping method is required."}), 400

    shipping_method = order_data.get("shipping_method")

    if not isinstance(shipping_method, str) or not shipping_method.strip() or shipping_method not in allowed_methods:
        return jsonify({"error": "Invalid shipping method."}), 400
    
    if "order_address" not in order_data:
        return jsonify({"error": "Order address is required."}), 400

    order_address = order_data.get("order_address")

    if not isinstance(order_address, str) or not order_address.strip():
        return jsonify({
            "error": "Order address must be a non-empty string."
        }), 400

    order_address = order_address.strip()

    # Preuzimanje proverene korpe.
    try:
        response = requests.get(
            f"{SHOPPING_CART_SERVICE_URL}/cart/checkout/validate",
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
        return jsonify({
            "error": "Shopping cart service is unavailable."
        }), 503

    if response.status_code not in (200, 400, 401, 403, 404, 409, 422):
        return jsonify({
            "error": "Shopping cart service is unavailable."
        }), 503

    try:
        data = response.json()
    except ValueError:
        return jsonify({
            "error": "Invalid shopping cart response."
        }), 502

    if not isinstance(data, dict):
        return jsonify({
            "error": "Invalid shopping cart response."
        }), 502

    # Prosleđujemo konkretan problem koji je Cart servis pronašao.
    if response.status_code != 200:
        return jsonify(data), response.status_code

    items = data.get("items")

    if not isinstance(items, list) or not items:
        return jsonify({
            "error": "Cart items must be a non-empty list."
        }), 502

    # Provera ukupne cene i iznosa popusta.
    try:
        total_price = Decimal(str(data.get("total_price")))
        discount_amount = Decimal(str(data.get("discount_amount")))
    except InvalidOperation:
        return jsonify({"error": "Invalid cart prices."}), 502

    if (
        not total_price.is_finite()
        or not discount_amount.is_finite()
        or total_price < 0
        or discount_amount < 0
    ):
        return jsonify({"error": "Invalid cart prices."}), 502

    # Provera svih stavki pre upisa u bazu.
    validated_items = []
    items_total = Decimal("0.00")

    for item in items:
        if not isinstance(item, dict):
            return jsonify({
                "error": "Each cart item must be an object."
            }), 502

        sku = item.get("sku")

        if not isinstance(sku, str) or not sku.strip():
            return jsonify({"error": "Invalid item SKU."}), 502

        quantity = item.get("quantity")

        if (
            not isinstance(quantity, int)
            or isinstance(quantity, bool)
            or quantity <= 0
        ):
            return jsonify({"error": "Invalid item quantity."}), 502

        try:
            unit_price = Decimal(str(item.get("unit_price")))
        except InvalidOperation:
            return jsonify({"error": "Invalid item price."}), 502

        if not unit_price.is_finite() or unit_price <= 0:
            return jsonify({"error": "Invalid item price."}), 502

        items_total += unit_price * quantity

        validated_items.append({
            "sku": sku.strip(),
            "quantity": quantity,
            "unit_price": unit_price
        })

    # Ukupna cena mora odgovarati zbiru stavki umanjenom za popust.
    if total_price != items_total - discount_amount:
        return jsonify({"error": "Invalid cart totals."}), 502

    order_number = str(uuid4())

    # Zajednički upis porudžbine i svih njenih stavki.
    try:
        order = Order(
            user_id=user_id,
            order_number=order_number,
            guest_token=guest_token,
            shipping_method=shipping_method,
            price=total_price + allowed_methods[shipping_method],
            order_address=order_address,
            order_status="pending"
        )

        db.session.add(order)
        db.session.flush()

        for item in validated_items:
            order_item = OrderItems(
                order_id=order.id,
                sku=item["sku"],
                quantity=item["quantity"],
                unit_price=item["unit_price"]
            )

            db.session.add(order_item)
            db.session.flush()

    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Could not create order."}), 500

    reservation_ids = []
    error_message = None
    error_status = None

    for item in validated_items:
        try:
            inventory_response = requests.post(
                f"{INVENTORY_SERVICE_URL}/inventory/reservations",
                headers={
                    "X-Service-Key": INVENTORY_SERVICE_KEY
                },
                json={
                    "sku": item["sku"],
                    "reserved_quantity": item["quantity"],
                    "order_id": order.id
                },
                timeout=5,
                allow_redirects=False
            )

        except requests.RequestException:
            error_message = "Inventory service is unavailable."
            error_status = 503
            break

        if inventory_response.status_code == 404:
            error_message = "SKU not found."
            error_status = 404
            break

        if inventory_response.status_code == 409:
            error_message = "Not enough stock available."
            error_status = 409
            break

        if inventory_response.status_code != 201:
            error_message = "Inventory service is unavailable."
            error_status = 503
            break

        try:
            reservation_data = inventory_response.json()
        except ValueError:
            error_message = "Invalid inventory response."
            error_status = 502
            break

        if not isinstance(reservation_data, dict):
            error_message = "Invalid inventory response."
            error_status = 502
            break

        reservation_id = reservation_data.get("reservation_id")

        if (not isinstance(reservation_id, int) or isinstance(reservation_id, bool) or reservation_id <= 0):
            error_message = "Invalid reservation ID."
            error_status = 502
            break

        reservation_ids.append(reservation_id)

    # Ako su sve rezervacije uspele, potvrđujemo upis porudžbine.
    if error_message is None:
        try:
            order.order_status = "awaiting_payment"
            db.session.commit()
        except SQLAlchemyError:
            error_message = "Could not create order."
            error_status = 500

    # Ovde dolazimo ako rezervisanje ili upis porudžbine nije uspeo.
    if error_message is not None:
        db.session.rollback()

        failed_ids = release_inventory_reservations(reservation_ids)

        if failed_ids:
            app.logger.error(
                "Reservation release not confirmed: %s",
                failed_ids
            )
            return jsonify({
                "error": "Could not confirm release of all reservations."
            }), 503

        return jsonify({"error": error_message}), error_status

    return jsonify({
        "success": "Order has been created successfully.",
        "order_number": order_number,
        "total_price": str(total_price + allowed_methods[shipping_method]),
        "shipping_cost": str(allowed_methods[shipping_method]),
        "discount_amount": str(discount_amount),
        "shipping_method": shipping_method,
    }), 201



@app.route("/orders", methods=['GET'])
@jwt_required(optional=False)
def show_order_history():

    user_id = get_jwt_identity()

    if user_id is not None:
        auth_error = check_token_with_auth()
        if auth_error is not None:
            return auth_error

        user_id = int(user_id)

    order_number = request.args.get("order_number", "").strip()

    query = db.select(Order).where(Order.user_id == user_id)

    if order_number:
        query = query.where(Order.order_number == order_number)

    order_data = db.session.scalars(
        query.order_by(Order.order_date.desc(), Order.id.desc())
    ).all()

    order_history = []

    for order in order_data:

        order_history.append({
            "order_id": order.id,
            "order_number": order.order_number,
            "price": str(order.price),
            "order_address": order.order_address,
            "order_status": order.order_status,
            "order_date": order.order_date.isoformat()
        })

    return jsonify(order_history), 200

@app.route("/orders/<int:order_id>", methods=['GET'])
@jwt_required(optional=True)
def show_single_order(order_id):

    user_id = get_jwt_identity()
    if user_id is not None:
        auth_error = check_token_with_auth()
        if auth_error is not None:
            return auth_error

        user_id = int(user_id)

    if user_id is not None:
        order = db.session.scalar(db.select(Order).where(Order.id == order_id, Order.user_id == user_id))
    else:
        guest_token = request.cookies.get("guest_token")

        if not guest_token:
            return jsonify({"error": "Guest token is required."}), 401
        
        order = db.session.scalar(db.select(Order).where(Order.id == order_id, Order.guest_token == guest_token, Order.user_id.is_(None)))

    if not order:
        return jsonify({"error": "Order not found."}), 404

    order_items = db.session.scalars(db.select(OrderItems).where(OrderItems.order_id == order_id)).all()

    items = []

    for item in order_items:

        items.append({
            "order_item_id": item.id,
            "sku": item.sku,
            "quantity": item.quantity,
            "unit_price": str(item.unit_price)
        })

    return jsonify({
        "id": order.id,
        "order_number": order.order_number,
        "price": str(order.price),
        "order_address": order.order_address,
        "order_status": order.order_status,
        "order_date": order.order_date.isoformat(),
        "items": items
    }), 200

@app.route("/orders/<int:order_id>/cancel", methods=["POST"])
@jwt_required()
def cancel_order(order_id):

    auth_error = check_token_with_auth()
    if auth_error is not None:
        return auth_error

    try:
        user_id = int(get_jwt_identity())
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid token identity."}), 401

    # Prvo potvrđujemo otkazivanje u Order bazi.
    try:
        order = db.session.scalar(
            db.select(Order).where(
                Order.id == order_id,
                Order.user_id == user_id
            )
        )

        if order is None:
            return jsonify({"error": "Order not found."}), 404

        # Već otkazana porudžbina može ponovo pokušati
        # oslobađanje rezervacija.
        if order.order_status not in ("pending", "cancelled"):
            return jsonify({
                "error": "Order cannot be cancelled in its current status."
            }), 409

        if order.order_status == "pending":
            result = db.session.execute(
                update(Order)
                .where(
                    Order.id == order_id,
                    Order.user_id == user_id,
                    Order.order_status == "pending"
                )
                .values(order_status="cancelled")
            )

            if result.rowcount != 1:
                db.session.rollback()
                return jsonify({
                    "error": "Order status changed. Please repeat the request."
                }), 409

            db.session.commit()

        else:
            # Završavamo transakciju čitanja pre HTTP poziva.
            db.session.rollback()

    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Could not cancel order."}), 500

    # Od ovog mesta porudžbina je već otkazana.
    # Ako oslobađanje nije potvrđeno, zahtev može da se ponovi.
    release_pending_response = {
        "error": (
            "Order is cancelled, but reservation release has not "
            "been confirmed. Please repeat this request."
        ),
        "order_id": order_id,
        "order_status": "cancelled",
        "retry_required": True
    }

    try:
        response = requests.get(
            f"{INVENTORY_SERVICE_URL}/inventory/orders/{order_id}/reservations",
            headers={
                "X-Service-Key": INVENTORY_SERVICE_KEY
            },
            timeout=5,
            allow_redirects=False
        )
    except requests.RequestException:
        return jsonify(release_pending_response), 503

    if response.status_code != 200:
        return jsonify(release_pending_response), 503

    try:
        inventory_data = response.json()
    except ValueError:
        return jsonify(release_pending_response), 502

    if not isinstance(inventory_data, dict):
        return jsonify(release_pending_response), 502

    reservation_ids = inventory_data.get("reservation_ids")

    if not isinstance(reservation_ids, list):
        return jsonify(release_pending_response), 502

    for reservation_id in reservation_ids:
        if (
            not isinstance(reservation_id, int)
            or isinstance(reservation_id, bool)
            or reservation_id <= 0
        ):
            return jsonify(release_pending_response), 502

    failed_ids = release_inventory_reservations(reservation_ids)

    if failed_ids:
        return jsonify(release_pending_response), 503

    return jsonify({
        "success": "Order has been cancelled successfully.",
        "order_id": order_id,
        "order_status": "cancelled",
        "inventory_release": "confirmed"
    }), 200

@app.route("/admin/orders", methods=['GET'])
@jwt_required(optional=False)
def show_all_orders():


    auth_error = check_token_with_auth()
    if auth_error is not None:
        return auth_error

    claim = get_jwt()
    role = claim.get("role")

    if role != "admin":
        return jsonify({"error": "Only admin can access."}) , 403

    query = db.select(Order)

    status = request.args.get("status")
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")

    if status:
        query = query.where(Order.order_status == status)

    try:
        if date_from:
            date_from = datetime.strptime(date_from, "%Y-%m-%d")
            query = query.where(Order.order_date >= date_from)

        if date_to:
            date_to = datetime.strptime(date_to, "%Y-%m-%d")
            next_day = date_to + timedelta(days=1)

            query = query.where(Order.order_date < next_day)


    except (ValueError, OverflowError):
        return jsonify({"error": "Invalid date. Use YYYY-MM-DD format and a supported date."}), 400

    if date_from and date_to and date_from > date_to:
        return jsonify({"error": "date_from must not be later than date_to."}), 400

    orders = db.session.scalars(query.order_by(Order.order_date.desc())).all()

    all_orders = []

    for order in orders:
        all_orders.append({
            "id": order.id,
            "user_id": order.user_id,
            "order_number": order.order_number,
            "price": str(order.price),
            "order_address": order.order_address,
            "order_status": order.order_status,
            "order_date": order.order_date.isoformat()
        })

    return jsonify(all_orders), 200

@app.route("/admin/orders/<int:order_id>/status", methods=['PATCH'])
@jwt_required(optional=False)
def update_order_status(order_id):

    auth_error = check_token_with_auth()
    if auth_error is not None:
        return auth_error

    claim = get_jwt()
    role = claim.get("role")

    if role != "admin":
        return jsonify({"error": "Only admin can access"}), 403

    order = db.session.scalar(db.select(Order).where(Order.id == order_id))

    if not order:
        return jsonify({"error": "Order not found."}), 404

    data = request.get_json()
    allowed_status = ["pending", "awaiting_payment", "paid", "processing", "shipped", "delivered", "cancelled", "refunded"]

    if not isinstance(data , dict):
        return jsonify({"error": "JSON body must be an object."}), 400

    if "order_status" not in data:
        return jsonify({"error": "Order status is required."}), 400

    order_status = data.get("order_status")

    if not isinstance(order_status, str) or not order_status.strip():
        return jsonify({"error": "Order status must be a string and cannot be empty."}), 400

    order_status = order_status.strip()

    if order_status not in allowed_status:
        return jsonify({"error": "Your status is not allowed."}), 400

    allowed_transitions = {
        "pending": ["awaiting_payment", "cancelled"],
        "awaiting_payment": ["paid", "cancelled"],
        "paid": ["processing", "refunded"],
        "processing": ["shipped", "refunded"],
        "shipped": ["delivered"],
        "delivered": ["refunded"],
        "cancelled": [],
        "refunded": [],
    }

    allowed_next_statuses = allowed_transitions.get(order.order_status , [])

    if order_status not in allowed_next_statuses:
        return jsonify({"error": "This order status change is not allowed."}), 409
    
    order.order_status = order_status
    db.session.commit()

    return jsonify({"success": "You have successfully updated order status."}), 200


@app.route("/admin/orders/<string:order_number>", methods=['GET'])
@jwt_required(optional=False)
def get_order_by_order_number(order_number):


    auth_error = check_token_with_auth()
    if auth_error is not None:
        return auth_error

    claim = get_jwt()
    role = claim.get("role")

    if role != "admin":
        return jsonify({"error": "Only Admin can access."}), 403

    order_exists = db.session.scalar(db.select(Order).where(Order.order_number == order_number))

    if not order_exists:
        return jsonify({"error": "Order not found."}), 404

    order_items = db.session.scalars(db.select(OrderItems).where(OrderItems.order_id == order_exists.id))

    items_list = []

    for item in order_items:

        items_list.append({
            "sku": item.sku,
            "quantity": item.quantity,
            "unit_price": item.unit_price,
        })

    return jsonify({
        "order": {
            "id": order_exists.id,
            "user_id": order_exists.user_id,
            "order_number": order_exists.order_number,
            "price": str(order_exists.price),
            "order_address": order_exists.order_address,
            "order_status": order_exists.order_status,
            "order_date": order_exists.order_date.isoformat()
        },
        "order_items": items_list
    }), 200


@app.route("/internal/orders/<int:order_id>/payment-status", methods=["PATCH"])
def update_payment_status(order_id):

    order_key = request.headers.get("X-Order-Service-Key")

    if not ORDER_SERVICE_KEY or order_key != ORDER_SERVICE_KEY:
        return jsonify({"error": "Invalid order service key."}), 401

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "JSON body must be an object."}), 400

    if data.get("payment_status") != "succeeded":
        return jsonify({"error": "Invalid payment status."}), 400

    try:
        order_exists = db.session.get(Order, order_id)

        if not order_exists:
            return jsonify({"error": "Order not found."}), 404

        if order_exists.order_status not in ("awaiting_payment", "paid"):
            return jsonify({"error": "Invalid order status."}), 409

        order_exists.order_status = "paid"

        db.session.commit()

    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Failed to update order status."}), 500

    try:
        shipping_response = requests.post(
            f"{SHIPPING_SERVICE_URL}/shipments",
            headers={
                "X-Shipping-Service-Key": SHIPPING_SERVICE_KEY
            },
            json={
                "order_id": order_id,
            },
            timeout=10
        )

    except requests.RequestException:
        return jsonify({"error": "Shipping service is unavailable."}), 503

    already_exists = False

    if shipping_response.status_code == 409:
        try:
            already_exists = (
                shipping_response.json().get("error")
                == "Shipment already exists."
            )
        except (ValueError, AttributeError):
            pass

    if shipping_response.status_code != 201 and not already_exists:
        return jsonify({"error": "Failed to create shipment."}), 502

    return jsonify({
        "success": "Order payment confirmed and shipment created."
    }), 200

@app.route("/internal/orders/<int:order_id>", methods=["GET"])
def get_internal_order(order_id):

    shipping_key = request.headers.get("X-Shipping-Service-Key")

    if not shipping_key or SHIPPING_SERVICE_KEY != shipping_key:
        return jsonify({"error": "Invalid or missing shipping service key."}), 401

    try:
        order_exists = db.session.scalar(db.select(Order).where(Order.id == order_id))
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": " Failed to retrieve order."}), 500
    
    if not order_exists:
        return jsonify({"error": "Order not found."}), 404

    return jsonify({
        "order_id": order_id,
        "order_status": order_exists.order_status,
        "shipping_method": order_exists.shipping_method
    }), 200


if __name__ == "__main__":
    app.run(debug=True, port=5003, host="0.0.0.0")