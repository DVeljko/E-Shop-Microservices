from flask import Flask, jsonify, request
from models import db, Shipping
from flask_migrate import Migrate
from flask_jwt_extended import JWTManager, jwt_required, get_jwt_identity
from dotenv import load_dotenv
import os
import requests
from decimal import Decimal
import uuid
from sqlalchemy.exc import SQLAlchemyError

load_dotenv()

app = Flask(__name__)

app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///shipping.db"
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config["JWT_SECRET_KEY"] = os.getenv("JWT_SECRET_KEY")

AUTH_SERVICE_URL = os.getenv("AUTH_SERVICE_URL")
SHIPPING_SERVICE_KEY = os.getenv("SHIPPING_SERVICE_KEY")
ORDER_SERVICE_URL = os.getenv("ORDER_SERVICE_URL")

db.init_app(app)

jwt = JWTManager(app)
migrate = Migrate(app, db)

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


@app.route("/shipments", methods=['POST'])
def create_shipment():

    shipping_key = request.headers.get("X-Shipping-Service-Key")

    if not SHIPPING_SERVICE_KEY or shipping_key != SHIPPING_SERVICE_KEY:
        return jsonify({"error": "Invalid shipping service key."}), 401

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "JSON body must be an object."}), 400

    order_id = data.get("order_id")


    if not isinstance(order_id , int) or isinstance(order_id, bool) or order_id <= 0:
        return jsonify({"error": "Order ID must be a positive integer."}), 400

    allowed_shipping_methods = {
        "free": Decimal("0"),
        "standard": Decimal("5"),
        "express": Decimal("15"),
    }

    try:
        order_exists = requests.get(
            f"{ORDER_SERVICE_URL}/internal/orders/{order_id}",
            headers={
                "X-Shipping-Service-Key": SHIPPING_SERVICE_KEY
            },
            timeout=5
        )
    except requests.RequestException:
        return jsonify({"error": "Order service is currently unavailable."}), 503

    if order_exists.status_code == 404:
        return jsonify({"error": "Order not found."}), 404

    if order_exists.status_code != 200:
        return jsonify({"error": "There was a problem with order service."}), 502

    try:
        order_data = order_exists.json()
    except ValueError:
        return jsonify({"error": "Invalid response from order service."}), 502

    if not isinstance(order_data, dict):
        return jsonify({"error": "Invalid order data."}), 502

    if order_data.get("order_status") != "paid":
        return jsonify({"error": "Order must be paid before shipment."}), 409

    shipping_method = order_data.get("shipping_method")

    if not isinstance(shipping_method, str) or shipping_method not in allowed_shipping_methods:
        return jsonify({"error": "Invalid shipping method received from order service."}), 502


    try:
        shipping_exists = db.session.scalar(db.select(Shipping).where(Shipping.order_id == order_id))

        if shipping_exists:
            return jsonify({"error": "Shipment already exists."}), 409

        shipping_cost = allowed_shipping_methods[shipping_method]
        tracking_number = str(uuid.uuid4())

        shipping = Shipping(
            order_id=order_id,
            shipping_method=shipping_method,
            shipping_cost=shipping_cost,
            tracking_number=tracking_number
        )
    

        db.session.add(shipping)
        db.session.commit()

        return jsonify({"success": "Shipment has been created successfully."}), 201

    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Failed to create shipment due to a database error."}), 500







if __name__ == "__main__":
    app.run(debug=True, port=5010, host="0.0.0.0")