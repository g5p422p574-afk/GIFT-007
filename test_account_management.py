from datetime import datetime, timedelta

import pytest
from flask import Flask
from werkzeug.security import check_password_hash, generate_password_hash

from csrf import csrf_protect
from models import db, Order, OrderItem, Product, Store, User
from routes.home import home_bp
from routes.orders import orders_bp
from routes.products import products_bp


@pytest.fixture()
def app(monkeypatch):
    test_app = Flask(__name__, template_folder="templates", static_folder="static")
    test_app.config.update(
        SECRET_KEY="test-secret",
        SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        TESTING=True,
        UPLOAD_FOLDER="uploads",
    )
    db.init_app(test_app)
    csrf_protect(test_app)
    test_app.register_blueprint(home_bp)
    test_app.register_blueprint(orders_bp, url_prefix="/orders")
    test_app.register_blueprint(products_bp, url_prefix="/admin")

    @test_app.route("/uploads/<path:filename>")
    def uploaded_file(filename):
        return filename

    @test_app.template_filter("cst")
    def cst_filter(value, fmt="%m-%d %H:%M"):
        return (value + timedelta(hours=8)).strftime(fmt) if value else ""

    monkeypatch.setattr("routes.products.audit.log", lambda *args, **kwargs: None)

    with test_app.app_context():
        db.create_all()
        admin = User(
            store_name="管理员", phone="admin",
            password_hash=generate_password_hash("admin-password"), is_admin=True,
        )
        target = User(
            store_name="旧店名", phone="13800000001",
            password_hash=generate_password_hash("old-password"), is_admin=False,
        )
        other = User(
            store_name="其他店", phone="13800000002",
            password_hash=generate_password_hash("other-password"), is_admin=False,
        )
        db.session.add_all([admin, target, other])
        db.session.flush()
        db.session.add_all([
            Store(user_id=target.id, store_name="深圳福田店"),
            Store(user_id=target.id, store_name="深圳南山店"),
            Store(user_id=other.id, store_name="广州天河店"),
        ])
        db.session.commit()
        test_app.config["IDS"] = {
            "admin": admin.id, "target": target.id, "other": other.id,
        }
        yield test_app
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(app):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["admin_id"] = app.config["IDS"]["admin"]
        sess["is_admin"] = True
        sess["_csrf_token"] = "token"
    return client


def test_product_delete_is_soft_and_preserves_order_history(app, client):
    with app.app_context():
        target = User.query.get(app.config["IDS"]["target"])
        store = target.stores[0]
        product = Product(
            name="历史商品", shelf_no="H8", sku="HISTORY-8", price=88,
        )
        db.session.add(product)
        db.session.flush()
        order = Order(
            store_id=store.id,
            user_id=target.id,
            customer_name="历史客户",
            customer_address="历史地址",
            total_amount=176,
        )
        db.session.add(order)
        db.session.flush()
        item = OrderItem(
            order_id=order.id,
            product_id=product.id,
            quantity=2,
            unit_price=88,
            product_name=product.name,
            product_sku=product.sku,
            product_shelf_no=product.shelf_no,
        )
        db.session.add(item)
        db.session.commit()
        product_id = product.id
        item_id = item.id

    with client.session_transaction() as sess:
        sess["cart"] = {str(product_id): 1}

    response = client.post(
        f"/admin/product/{product_id}/delete",
        headers={"X-CSRF-Token": "token"},
    )

    assert response.status_code == 302
    with app.app_context():
        product = db.session.get(Product, product_id)
        item = db.session.get(OrderItem, item_id)
        assert product is not None
        assert product.is_deleted is True
        assert product.is_out_of_stock is True
        assert item is not None
        assert item.display_name == "历史商品"
        assert item.display_sku == "HISTORY-8"
        assert item.display_shelf_no == "H8"

    storefront = client.get("/").get_data(as_text=True)
    admin_products = client.get("/admin/").get_data(as_text=True)
    assert "历史商品" not in storefront
    assert "历史商品" not in admin_products
    with client.session_transaction() as sess:
        assert str(product_id) not in sess.get("cart", {})


def test_accounts_can_be_searched_by_store_name(app, client):
    response = client.get("/admin/accounts?q=福田")
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "账号管理" in html
    assert "深圳福田店" in html
    assert "深圳南山店" in html
    assert "13800000001" in html
    assert "13800000002" not in html

    legacy_name_response = client.get("/admin/accounts?q=旧店名")
    assert "13800000001" not in legacy_name_response.get_data(as_text=True)


def test_admin_can_reset_password_without_old_password(app, client):
    target_id = app.config["IDS"]["target"]
    response = client.post(
        f"/admin/account/{target_id}/reset-password",
        data={
            "csrf_token": "token",
            "new_password": "new-password-123",
            "confirm_password": "new-password-123",
            "q": "福田",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "密码已重置" in response.get_data(as_text=True)
    with app.app_context():
        target = db.session.get(User, target_id)
        assert check_password_hash(target.password_hash, "new-password-123")


def test_mismatched_password_is_rejected(app, client):
    target_id = app.config["IDS"]["target"]
    with app.app_context():
        old_hash = db.session.get(User, target_id).password_hash
    response = client.post(
        f"/admin/account/{target_id}/reset-password",
        data={
            "csrf_token": "token",
            "new_password": "new-password-123",
            "confirm_password": "different-password",
        },
        follow_redirects=True,
    )
    assert "两次输入的新密码不一致" in response.get_data(as_text=True)
    with app.app_context():
        assert db.session.get(User, target_id).password_hash == old_hash


def test_admin_account_cannot_be_reset(app, client):
    admin_id = app.config["IDS"]["admin"]
    response = client.post(
        f"/admin/account/{admin_id}/reset-password",
        data={
            "csrf_token": "token",
            "new_password": "new-password-123",
            "confirm_password": "new-password-123",
        },
    )
    assert response.status_code == 404


def test_inventory_sync_feature_is_removed(app):
    routes = {rule.rule for rule in app.url_map.iter_rules()}
    assert "/admin/sales/sync" not in routes
    assert "inventory_sync" not in db.metadata.tables

    app.jinja_env.get_template("admin_sales.html")
    template_source = app.jinja_env.loader.get_source(
        app.jinja_env, "admin_sales.html"
    )[0]
    assert "同步到库存系统" not in template_source
    assert "products.sales_sync" not in template_source


def test_finance_can_filter_revenue_to_each_allowed_checkout_period(app, client):
    with app.app_context():
        store = Store.query.filter_by(store_name="深圳福田店").one()
        # created_at is UTC; these map to Beijing 07:59, 08:00:00,
        # 08:00:01, 11:59, and 12:00. Canceled orders must never be counted.
        orders = [
            Order(store_id=store.id, customer_name="客户1", customer_address="地址",
                  total_amount=100, status="confirmed", created_at=datetime(2026, 10, 21, 23, 59)),
            Order(store_id=store.id, customer_name="客户2", customer_address="地址",
                  total_amount=200, status="confirmed", created_at=datetime(2026, 10, 22, 0, 0)),
            Order(store_id=store.id, customer_name="客户3", customer_address="地址",
                  total_amount=300, status="shipped", created_at=datetime(2026, 10, 22, 0, 0, 1)),
            Order(store_id=store.id, customer_name="客户4", customer_address="地址",
                  total_amount=350, status="shipped", created_at=datetime(2026, 10, 22, 3, 59)),
            Order(store_id=store.id, customer_name="客户5", customer_address="地址",
                  total_amount=400, status="shipped", created_at=datetime(2026, 10, 22, 4, 0)),
            Order(store_id=store.id, customer_name="客户6", customer_address="地址",
                  total_amount=900, status="canceled", created_at=datetime(2026, 10, 21, 23, 30)),
            Order(store_id=store.id, customer_name="客户7", customer_address="地址",
                  total_amount=800, status="canceled", created_at=datetime(2026, 10, 22, 5, 0)),
        ]
        db.session.add_all(orders)
        db.session.commit()

    early_response = client.get(
        "/admin/finance?date_from=2026-10-22&date_to=2026-10-22&time_period=early"
    )
    early_html = early_response.get_data(as_text=True)

    assert early_response.status_code == 200
    assert '<option value="early" selected>' in early_html
    assert "¥300.00" in early_html
    assert "2 笔订单" in early_html
    assert "¥400.00" not in early_html
    assert "¥900.00" not in early_html

    late_response = client.get(
        "/admin/finance?date_from=2026-10-22&date_to=2026-10-22&time_period=late"
    )
    late_html = late_response.get_data(as_text=True)

    assert late_response.status_code == 200
    assert '<option value="late" selected>' in late_html
    assert "¥400.00" in late_html
    assert "1 笔订单" in late_html
    assert "¥100.00" not in late_html
    assert "¥800.00" not in late_html
