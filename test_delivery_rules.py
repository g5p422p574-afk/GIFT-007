import pytest
import csv
import io
from datetime import datetime, timedelta
from flask import Flask

from csrf import csrf_protect
from models import db, Order, OrderItem, Product, Store, User
from routes.home import home_bp, is_order_time_blocked
from routes.orders import orders_bp
from routes.products import products_bp


@pytest.fixture()
def app():
    test_app = Flask(__name__, template_folder="templates", static_folder="static")
    test_app.config.update(
        SECRET_KEY="test-secret",
        SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        TESTING=True,
        UPLOAD_FOLDER="uploads",
    )
    test_app.jinja_env.filters["cst"] = lambda value, fmt="%m-%d %H:%M": value.strftime(fmt)
    test_app.jinja_env.filters["thumbnail"] = lambda value: value
    db.init_app(test_app)
    csrf_protect(test_app)
    test_app.register_blueprint(home_bp)
    test_app.register_blueprint(orders_bp, url_prefix="/orders")
    test_app.register_blueprint(products_bp, url_prefix="/admin")

    @test_app.route("/uploads/<path:filename>")
    def uploaded_file(filename):
        return filename

    with test_app.app_context():
        db.create_all()
        user = User(store_name="测试店", phone="13800000000", password_hash="x")
        db.session.add(user)
        db.session.flush()
        store = Store(user_id=user.id, store_name="测试店")
        company = Product(name="公司商品", shelf_no="A1", sku="SKU-1", price=10)
        factory = Product(name="厂家商品", shelf_no="B1", sku="", price=20)
        company_two = Product(name="公司商品二", shelf_no="A2", sku=" SKU-2 ", price=30)
        db.session.add_all([store, company, factory, company_two])
        db.session.commit()
        test_app.config["IDS"] = {
            "user": user.id,
            "store": store.id,
            "company": company.id,
            "factory": factory.id,
            "company_two": company_two.id,
        }
        yield test_app
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(app):
    client = app.test_client()
    ids = app.config["IDS"]
    with client.session_transaction() as sess:
        sess["user_id"] = ids["user"]
        sess["store_id"] = ids["store"]
        sess["_csrf_token"] = "token"
    return client


def add(client, product_id):
    return client.post(
        f"/cart/add/{product_id}",
        headers={"X-CSRF-Token": "token", "X-Requested-With": "XMLHttpRequest"},
    )


@pytest.mark.parametrize(
    ("beijing_hour", "blocked"),
    [(0, False), (7, False), (8, True), (11, True), (12, False), (17, False), (23, False)],
)
def test_order_time_restriction_uses_beijing_8_to_12(beijing_hour, blocked):
    beijing_time = datetime(2026, 1, 1, beijing_hour, 0, 0)
    utc_time = beijing_time - timedelta(hours=8)

    assert is_order_time_blocked(utc_time) is blocked


def create_order_with_unsorted_shelves(app):
    ids = app.config["IDS"]
    with app.app_context():
        product_a10 = Product(name="A10商品", shelf_no="A10", sku="SKU-10", price=10)
        db.session.add(product_a10)
        db.session.flush()
        order = Order(
            store_id=ids["store"],
            customer_name="测试客户",
            customer_address="测试地址",
        )
        db.session.add(order)
        db.session.flush()
        db.session.add_all([
            OrderItem(order_id=order.id, product_id=ids["factory"], quantity=1, unit_price=20),
            OrderItem(order_id=order.id, product_id=product_a10.id, quantity=1, unit_price=10),
            OrderItem(order_id=order.id, product_id=ids["company_two"], quantity=1, unit_price=30),
            OrderItem(order_id=order.id, product_id=ids["company"], quantity=1, unit_price=10),
        ])
        db.session.commit()
        return order.id


def assert_shelf_order(response):
    html = response.get_data(as_text=True)
    positions = [html.index(f">{shelf}<") for shelf in ("A1", "A2", "A10", "B1")]
    assert positions == sorted(positions)


def test_single_print_sorts_items_by_shelf_number(app, client):
    order_id = create_order_with_unsorted_shelves(app)

    response = client.get(f"/orders/{order_id}/print")

    assert response.status_code == 200
    assert_shelf_order(response)


def test_batch_print_sorts_each_order_by_shelf_number(app, client):
    order_id = create_order_with_unsorted_shelves(app)
    with client.session_transaction() as sess:
        sess["is_admin"] = True

    response = client.get(f"/orders/batch-print?ids={order_id}")

    assert response.status_code == 200
    assert_shelf_order(response)


def test_labels_and_same_delivery_products_can_share_cart(app, client):
    ids = app.config["IDS"]
    page = client.get("/")
    assert "公司直发" in page.get_data(as_text=True)
    assert "厂家直发" in page.get_data(as_text=True)
    assert add(client, ids["company"]).status_code == 200
    assert add(client, ids["company_two"]).status_code == 200


@pytest.mark.parametrize("first,second", [("company", "factory"), ("factory", "company")])
def test_mixed_delivery_is_rejected_with_exact_message(app, client, first, second):
    ids = app.config["IDS"]
    assert add(client, ids[first]).status_code == 200
    response = add(client, ids[second])
    assert response.status_code == 409
    assert response.get_json()["message"] == "厂家直发和公司直发商品不允许同时加入购物车下单，请先清空购物车"
    with client.session_transaction() as sess:
        assert str(ids[second]) not in sess["cart"]


def test_legacy_mixed_cart_cannot_checkout(app, client):
    ids = app.config["IDS"]
    with client.session_transaction() as sess:
        sess["cart"] = {str(ids["company"]): 1, str(ids["factory"]): 1}
    response = client.get("/order/create", follow_redirects=True)
    assert response.request.path == "/cart"
    assert "厂家直发和公司直发商品不允许同时加入购物车下单，请先清空购物车" in response.get_data(as_text=True)


def test_reorder_cannot_mix_with_existing_cart(app, client):
    ids = app.config["IDS"]
    with app.app_context():
        order = Order(
            store_id=ids["store"], user_id=ids["user"], customer_name="张三",
            customer_address="测试地址", total_amount=20,
        )
        db.session.add(order)
        db.session.flush()
        db.session.add(OrderItem(order_id=order.id, product_id=ids["factory"], quantity=2, unit_price=20))
        db.session.commit()
        order_id = order.id
    with client.session_transaction() as sess:
        sess["cart"] = {str(ids["company"]): 1}
    response = client.post(
        f"/orders/{order_id}/reorder", data={"csrf_token": "token"},
        follow_redirects=True,
    )
    assert "厂家直发和公司直发商品不允许同时加入购物车下单，请先清空购物车" in response.get_data(as_text=True)
    with client.session_transaction() as sess:
        assert sess["cart"] == {str(ids["company"]): 1}


def create_shipped_order(app, tracking_no="OLD-TRACKING"):
    ids = app.config["IDS"]
    with app.app_context():
        order = Order(
            store_id=ids["store"],
            user_id=ids["user"],
            customer_name="测试客户",
            customer_address="测试地址",
            status="shipped",
            tracking_no=tracking_no,
        )
        db.session.add(order)
        db.session.commit()
        return order.id


def test_admin_can_update_tracking_number(app, client, monkeypatch):
    order_id = create_shipped_order(app)
    monkeypatch.setattr("routes.orders.audit.log", lambda *args, **kwargs: None)
    with client.session_transaction() as sess:
        sess["is_admin"] = True

    response = client.post(
        f"/orders/{order_id}/tracking/update",
        data={"csrf_token": "token", "tracking_no": " NEW-TRACKING-123 "},
    )

    assert response.status_code == 302
    with app.app_context():
        assert db.session.get(Order, order_id).tracking_no == "NEW-TRACKING-123"

    detail = client.get(f"/orders/{order_id}").get_data(as_text=True)
    assert "修改快递单号" in detail
    assert 'value="NEW-TRACKING-123"' in detail


def test_non_admin_cannot_update_tracking_number(app, client):
    order_id = create_shipped_order(app)

    response = client.post(
        f"/orders/{order_id}/tracking/update",
        data={"csrf_token": "token", "tracking_no": "UNAUTHORIZED"},
    )

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")
    with app.app_context():
        assert db.session.get(Order, order_id).tracking_no == "OLD-TRACKING"


def create_orders_for_admin_time_filters(app):
    ids = app.config["IDS"]
    with app.app_context():
        orders = [
            Order(
                store_id=ids["store"], customer_name="早段0759",
                customer_address="早段地址", total_amount=100,
                status="confirmed", created_at=datetime(2026, 10, 21, 23, 59),
            ),
            Order(
                store_id=ids["store"], customer_name="早段0800",
                customer_address="早段地址", total_amount=200,
                status="confirmed", created_at=datetime(2026, 10, 22, 0, 0),
            ),
            Order(
                store_id=ids["store"], customer_name="暂停时段",
                customer_address="暂停地址", total_amount=300,
                status="ordered", created_at=datetime(2026, 10, 22, 0, 0, 1),
            ),
            Order(
                store_id=ids["store"], customer_name="晚段1200",
                customer_address="晚段地址", total_amount=400,
                status="shipped", created_at=datetime(2026, 10, 22, 4, 0),
                tracking_no="TRACK-1200",
            ),
        ]
        db.session.add_all(orders)
        db.session.flush()
        db.session.add(OrderItem(
            order_id=orders[3].id, product_id=ids["company"], quantity=2,
            unit_price=10, product_name="导出商品",
        ))
        db.session.commit()


def test_admin_order_list_filters_the_same_checkout_periods_as_finance(app, client):
    create_orders_for_admin_time_filters(app)
    with client.session_transaction() as sess:
        sess["is_admin"] = True

    early = client.get(
        "/orders/?date_from=2026-10-22&date_to=2026-10-22&time_period=early"
    ).get_data(as_text=True)
    assert "00:00-08:00" in early
    assert "12:00-24:00" in early
    assert '<option value="early" selected>' in early
    assert "早段0759" in early
    assert "早段0800" in early
    assert "暂停时段" not in early
    assert "晚段1200" not in early

    late = client.get(
        "/orders/?date_from=2026-10-22&date_to=2026-10-22&time_period=late"
    ).get_data(as_text=True)
    assert '<option value="late" selected>' in late
    assert "晚段1200" in late
    assert "早段0759" not in late
    assert "早段0800" not in late
    assert "暂停时段" not in late


def test_admin_order_export_uses_filters_and_ignores_pagination(app, client):
    create_orders_for_admin_time_filters(app)
    with client.session_transaction() as sess:
        sess["is_admin"] = True

    response = client.get(
        "/orders/export?date_from=2026-10-22&date_to=2026-10-22"
        "&time_period=early&page=1&per_page=1"
    )

    assert response.status_code == 200
    assert response.mimetype == "text/csv"
    assert "attachment;" in response.headers["Content-Disposition"]
    rows = list(csv.reader(io.StringIO(response.data.decode("utf-8-sig"))))
    assert rows[0][:4] == ["订单号", "下单时间", "店名", "客户"]
    assert [row[3] for row in rows[1:]] == ["早段0800", "早段0759"]
    assert "暂停时段" not in response.data.decode("utf-8-sig")
    assert "晚段1200" not in response.data.decode("utf-8-sig")

    late_response = client.get(
        "/orders/export?date_from=2026-10-22&date_to=2026-10-22"
        "&time_period=late"
    )
    late_text = late_response.data.decode("utf-8-sig")
    assert "晚段1200" in late_text
    assert "导出商品 × 2" in late_text
    assert "TRACK-1200" in late_text


def test_non_admin_cannot_export_all_orders(app, client):
    response = client.get("/orders/export")

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/admin-login")
