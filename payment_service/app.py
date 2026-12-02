from flask import Flask, request, jsonify
from models import db , Payment
from flask_migrate import Migrate
from flask_jwt_extended import get_jwt_identity, jwt_required, JWTManager, get_jwt
import requests
import os
from dotenv import load_dotenv
from decimal import Decimal, InvalidOperation
from sqlalchemy.exc import SQLAlchemyError


from mock_provider import process_card_payment

load_dotenv()


app = Flask(__name__)

AUTH_SERVICE_URL = os.getenv("AUTH_SERVICE_URL")
ORDER_SERVICE_URL = os.getenv("ORDER_SERVICE")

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

    try:
        order_response = requests.get(
            f"{ORDER_SERVICE_URL}/orders/{order_id}",
            headers={
                "Authorization": request.headers.get("Authorization", "")
            },
            timeout=5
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
        amount=amount,
        status="pending"
    )

    try:
        db.session.add(payment)
        db.session.commit()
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

    payment_exists = db.session.scalar(db.select(Payment).where(Payment.id == payment_id))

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

    if not process_card_payment(card_token):
        payment_exists.status = "failed"
    else:
        payment_exists.status = "succeeded"

    try:
        db.session.commit()

    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Could not process payment."}), 500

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

        payment_exists = db.session.scalar(db.select(Payment).where(Payment.id == payment_id,Payment.user_id == user_id))
        if not payment_exists:
            return jsonify({"error": "Payment not found."}), 404

    else:
        payment_exists = db.session.scalar(db.select(Payment).where(Payment.id == payment_id, Payment.user_id.is_(None)))

        if not payment_exists:
            return jsonify({"error": "Payment not found."}), 404
        
        guest_token = request.cookies.get("guest_token") 

        if not guest_token:
            return jsonify({"error": "Guest token is required."}), 401
        
        try:
            response = requests.get(
                f"{ORDER_SERVICE_URL}/orders/{payment_exists.order_id}",
                cookies={
                    "guest_token": guest_token,
                },
                timeout=5,
                allow_redirects=False
            )

        except requests.RequestException:
            return jsonify({"error": "Service is unavailable."}), 503

        if response.status_code == 404:
            return jsonify({"error": "Order not found."}), 404

        if response.status_code == 401:
            return jsonify({"error": "Guest token is required."}), 401

        if response.status_code >= 500:
            return jsonify({
                "error": "Order service encountered an error."
            }), 502

        if response.status_code != 200:
            return jsonify({
                "error": "Unexpected order service response."
            }), 502

    return jsonify({
        "payment_id": payment_exists.id,
        "order_id": payment_exists.order_id,
        "amount": str(payment_exists.amount),
        "status": payment_exists.status,
        "date": payment_exists.date.isoformat()
    }), 200

        

    


    

    
    

    
if __name__ == "__main__":
    app.run(debug=True, port=5009, host="0.0.0.0")